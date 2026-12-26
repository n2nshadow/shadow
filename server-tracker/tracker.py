#!/usr/bin/env python3
"""DutyMapper server tracker.

Runs in GitHub Actions (.github/workflows/server-tracker.yml), one run after another:

  1. asks dutymapper.com which servers to watch (GET /api/servers/targets)
  2. asks each server for its status the way the in-game browser does (UDP getstatus + getinfo).
     The website can't do this itself: Cloudflare Workers have no UDP.
  3. posts what it heard to dutymapper.com (POST /api/servers/report), ROUNDS times, GAP seconds apart
  4. redraws a server's banners (banner.py) and uploads them (POST /api/servers/banner) as soon as its
     map, mode or status changes, with new player counts at the end of the run, and at least every
     REFRESH seconds (the day's graph moves on). Each upload costs a storage write, so not every round.

There is no password: every request carries the token GitHub signs for this workflow (OIDC), and
dutymapper.com checks GitHub's signature, the repo and the workflow before it accepts anything.

Local test without posting:  python tracker.py --dry-run
"""
import concurrent.futures
import json
import os
import re
import secrets
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

SITE = os.environ.get("DUTYMAPPER_URL", "https://dutymapper.com").rstrip("/")
ROUNDS = int(os.environ.get("ROUNDS", "4"))
GAP = int(os.environ.get("GAP", "60"))
REFRESH = int(os.environ.get("REFRESH", "600"))
BANNER_STYLE = "studio-v1"  # redraw stored banners once when the visual theme changes
DRY = "--dry-run" in sys.argv
UA = "dutymapper-server-tracker (+https://github.com/n2nshadow/shadow)"
PLAYER = re.compile(rb'^(-?\d+) (-?\d+) "(.*)"$')


def ask(ip, port, command, timeout=2.5, tries=2, expected=None, challenge=None):
    """One UDP query; returns (payload lines, round trip ms) or (None, None)."""
    for _ in range(tries):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout)
        try:
            start = time.monotonic()
            # Connected UDP accepts replies only from this exact game endpoint.
            s.connect((ip, port))
            s.send(b"\xff\xff\xff\xff" + command)
            data = s.recv(65535)
            lines = data.split(b"\n")
            if expected and (len(lines) < 2 or lines[0] != b"\xff\xff\xff\xff" + expected):
                continue
            if challenge and cvars(lines[1]).get("challenge") != challenge:
                continue
            return lines, round((time.monotonic() - start) * 1000)
        except OSError:
            continue
        finally:
            s.close()
    return None, None


def cvars(line):
    fields = line.decode("latin-1").split("\\")[1:]
    return dict(zip(fields[0::2], fields[1::2]))


def cod4x_summary(ip, port):
    """A compact CoD4x reply can survive when the much larger roster is lost."""
    offline = {"ip": ip, "port": port, "online": False}
    nonce = secrets.token_hex(8)
    lines, rtt = ask(ip, port, b"getinfo " + nonce.encode() + b"\n",
                     expected=b"infoResponse", challenge=nonce)
    if not lines or len(lines) < 2:
        return offline
    raw = cvars(lines[1])
    if not all(raw.get(k, "").strip() for k in ("mapname", "gametype", "hostname")):
        return offline
    counts = [raw.get(k, "") for k in ("g_humanplayers", "clients", "sv_maxclients")]
    if not all(re.fullmatch(r"[0-9]{1,3}", n) for n in counts):
        return offline
    humans, connected, capacity = map(int, counts)
    if not (humans <= connected <= capacity <= 128 and capacity > 0):
        return offline
    # The site needs totals and the map, never placeholder players or old scores.
    info = {"mapname": raw["mapname"], "g_gametype": raw["gametype"],
            "sv_hostname": raw["hostname"], "sv_maxclients": str(capacity),
            "g_humanplayers": str(humans), "cod4x_clients": str(connected),
            "cod4x_counts_source": "getinfo", "shortversion": raw.get("shortversion", "")}
    return {"ip": ip, "port": port, "game": "cod4", "online": True,
            "rtt_ms": rtt, "info": info, "players": []}


def check(ip, port, game="cod4"):
    if game == "iw4x":
        return check_iw4x(ip, port)
    if game == "t6":
        return check_t6(ip, port)
    if game == "t4":
        return check_t4(ip, port)
    lines, rtt = ask(ip, port, b"getstatus")
    if not lines or len(lines) < 2 or lines[0] != b"\xff\xff\xff\xffstatusResponse" or not lines[1]:
        return cod4x_summary(ip, port)
    info = cvars(lines[1])
    if not info.get("mapname"):
        return cod4x_summary(ip, port)
    info.pop("cod4x_counts_source", None)
    info.pop("cod4x_clients", None)
    players = []
    for line in lines[2:]:
        m = PLAYER.match(line.strip())
        if m:
            players.append({"score": int(m.group(1)), "ping": int(m.group(2)), "name": m.group(3).decode("latin-1")})
    # getinfo carries the server's own count of real people (CoD4x: g_humanplayers)
    more, _ = ask(ip, port, b"getinfo xxx", tries=1)
    if more and len(more) > 1:
        extra = cvars(more[1])
        if "g_humanplayers" in extra:
            info["g_humanplayers"] = extra["g_humanplayers"]
    return {"ip": ip, "port": port, "online": True, "rtt_ms": rtt, "info": info, "players": players}


def iw4x_http_status(ip, port):
    """IW4x's public status endpoint includes spectators and explicit bot flags.

    UDP clients excludes spectators; UDP bots includes them. Only this complete
    roster can supply exact human/bot totals without mistaking spectators for bots.
    """
    req = urllib.request.Request(f"http://{ip}:{port}/info", headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=2.5) as response:
        raw = response.read(262145)
    if len(raw) > 262144:
        raise ValueError("IW4x status response too large")
    body = json.loads(raw)
    status, roster = body.get("status", {}), body.get("players")
    if status.get("gamename", "").upper() != "IW4" or not isinstance(roster, list) or len(roster) > 128:
        raise ValueError("Not an IW4x status roster")
    players = []
    for player in roster:
        if not isinstance(player, dict) or player.get("test_client") not in (True, False, 0, 1, "0", "1"):
            raise ValueError("Incomplete IW4x player data")
        players.append({"name": str(player.get("name", "")), "score": int(player.get("score", 0)),
                        "ping": int(player.get("ping", 0)), "bot": player["test_client"] in (True, 1, "1")})
    return status, players


def check_iw4x(ip, port):
    """Use IW4x identity/challenge checks and retain UDP status if HTTP is disabled."""
    offline = {"ip": ip, "port": port, "game": "iw4x", "online": False}
    nonce = secrets.token_hex(8)
    # IW4x requires a separator after the command, unlike CoD4's bare getstatus.
    lines, rtt = ask(ip, port, b"getinfo\n" + nonce.encode(), expected=b"infoResponse", challenge=nonce)
    if not lines or len(lines) < 2:
        return offline
    info = cvars(lines[1])
    if info.get("gamename", "").upper() != "IW4" or info.get("sv_running") == "0" or info.get("matchtype") == "0":
        return offline
    status, players = {}, []
    rows, _ = ask(ip, port, b"getstatus\n" + nonce.encode(), tries=1, expected=b"statusResponse", challenge=nonce)
    if rows and len(rows) > 1 and cvars(rows[1]).get("gamename", "").upper() == "IW4":
        status = cvars(rows[1])
        for row in rows[2:]:
            match = PLAYER.match(row.strip())
            if match:
                players.append({"score": int(match.group(1)), "ping": int(match.group(2)),
                                "name": match.group(3).decode("latin-1"), "bot": False})
    status.update({"gamename": "IW4", "sv_hostname": info.get("hostname", status.get("sv_hostname", "")),
                   "g_gametype": info.get("gametype", status.get("g_gametype", "")),
                   "mapname": info.get("mapname", ""), "sv_maxclients": info.get("sv_maxclients", "0"),
                   "g_humanplayers": info.get("clients", "0"),
                   "iw4x_bots_and_spectators": info.get("bots", "0"), "iw4x_counts_source": "udp"})
    try:
        detailed, roster = iw4x_http_status(ip, port)
        if detailed.get("matchtype") == "0":
            return offline
        status.update(detailed)
        players = roster
        status.update({"g_humanplayers": str(sum(not p["bot"] for p in players)),
                       "iw4x_bots": str(sum(p["bot"] for p in players)), "iw4x_counts_source": "http"})
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        pass  # UDP still provides honest availability and active player counts.
    return {"ip": ip, "port": port, "game": "iw4x", "online": True, "rtt_ms": rtt, "info": status, "players": players}


# World at War on Plutonium says PT4MP; the 2008 game says its full title.
T4_IDENTITIES = frozenset({"t4", "t4mp", "t4sp", "pt4", "pt4mp", "pt4sp", "callofdutyworldatwar"})


def check_t4(ip, port):
    """World at War (Plutonium T4). The roster marks bots with ping 999, like stock CoD4; the site reads that.

    Returns None when the server is up but its player list didn't arrive: a full server's reply is
    large enough to get lost on the way, and that must not be reported as offline or as empty.
    """
    offline = {"ip": ip, "port": port, "game": "t4", "online": False}

    def mine(values):
        name = re.sub(r"[^a-z0-9]", "", values.get("gamename", "").lower())
        return not name or name in T4_IDENTITIES

    nonce = secrets.token_hex(8)
    rows, rtt = ask(ip, port, b"getstatus " + nonce.encode(), tries=3, expected=b"statusResponse", challenge=nonce)
    if not rows:
        nonce = secrets.token_hex(8)
        more, _ = ask(ip, port, b"getinfo " + nonce.encode(), expected=b"infoResponse", challenge=nonce)
        info = cvars(more[1]) if more else {}
        return None if info.get("mapname") and mine(info) else offline
    info = cvars(rows[1])
    if not info.get("mapname") or not mine(info):
        return offline
    players = []
    for row in rows[2:]:
        m = PLAYER.match(row.strip())
        if m and len(players) < 128:
            players.append({"score": int(m.group(1)), "ping": int(m.group(2)), "name": m.group(3).decode("latin-1")})
    return {"ip": ip, "port": port, "game": "t4", "online": True, "rtt_ms": rtt, "info": info, "players": players}


# Registered targets declare game=t6. Both BO2 modes may omit gamename;
# an explicit identity still must belong to the T6 family.
T6_IDENTITIES = frozenset({"t6", "t6mp", "t6zm", "pt6", "pt6mp", "pt6zm",
                           "plutoniumt6", "plutoniumt6mp", "plutoniumt6zm",
                           "blackops2", "blackopsii", "callofdutyblackops2", "callofdutyblackopsii"})


def t6_count(value):
    """Accept only a bounded integer count; absent/invalid is not zero."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,3}", value):
        return None
    count = int(value)
    return count if count <= 128 else None


def t6_vars(lines):
    if not lines or len(lines) < 2 or not lines[1].startswith(b"\\"):
        return {}
    return cvars(lines[1].split(b"\0", 1)[0].rstrip(b"\r"))


def t6_identity(info):
    name = re.sub(r"[^a-z0-9]", "", info.get("gamename", "").lower())
    return None if not name else name in T6_IDENTITIES


T6_STATUS_FEEDS = {
    ("158.69.3.22", 28962): "https://panel.xtremeidiots.net/server-status/bo2.json",
}


def t6_server_rules(report, complete_roster=True):
    """Apply XI's confirmed bot naming rule only to its registered BO2 endpoint."""
    if not report.get("online") or (report.get("ip"), report.get("port")) != ("158.69.3.22", 28962):
        return report
    info = dict(report["info"])
    players = [{**player, "bot": re.sub(r"\^[0-9]", "", player["name"]).strip().casefold().startswith("[3arc]")}
               for player in report["players"]]
    total = t6_count(info.get("t6_clients"))
    if (complete_roster and report.get("roster_complete") is not False
            and report.get("roster_incomplete") is not True and total is not None and len(players) == total):
        bots = sum(player["bot"] for player in players)
        info.update({"g_humanplayers": str(total - bots), "t6_bots": str(bots)})
    return {**report, "info": info, "players": players}


class T6NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def t6_snapshot(ip, port):
    """Read the pinned, public status snapshot for a server that blocks remote queries."""
    url = T6_STATUS_FEEDS.get((ip, port))
    if not url:
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        opener = urllib.request.build_opener(T6NoRedirect())
        with opener.open(req, timeout=2.5) as response:
            if response.geturl() != url or response.getcode() != 200:
                return None
            raw = response.read(65537)
        if len(raw) > 65536:
            return None
        body = json.loads(raw)
        if (not isinstance(body, dict) or type(body.get("schema")) is not int or body["schema"] != 1
                or body.get("game") != "t6" or body.get("address") != f"{ip}:{port}"
                or type(body.get("online")) is not bool):
            return None
        checked = datetime.strptime(body["checked_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        if not -10 <= time.time() - checked <= 90:
            return None
        report = {"ip": ip, "port": port, "game": "t6", "online": body["online"]}
        for key in ("roster_complete", "roster_incomplete"):
            if key in body:
                if type(body[key]) is not bool:
                    return None
                report[key] = body[key]
        if not body["online"]:
            return report
        source, roster = body.get("info"), body.get("players")
        if not isinstance(source, dict) or not isinstance(roster, list) or len(roster) > 128:
            return None
        info = {}
        for key in ("gamename", "sv_hostname", "mapname", "g_gametype", "fs_game"):
            value = source.get(key, "")
            if not isinstance(value, str) or len(value) > 1024:
                return None
            info[key] = value
        if t6_identity(info) is False or not (info["sv_hostname"] or info["mapname"]):
            return None
        for key in ("sv_maxclients", "t6_clients", "g_humanplayers", "t6_bots"):
            if key in source:
                value = t6_count(source[key])
                if value is None:
                    return None
                info[key] = str(value)
        total = t6_count(info.get("t6_clients"))
        humans, bots = t6_count(info.get("g_humanplayers")), t6_count(info.get("t6_bots"))
        if total is not None and (sum(value or 0 for value in (humans, bots)) > total):
            return None
        players = []
        for player in roster:
            if not isinstance(player, dict) or not isinstance(player.get("name"), str) or len(player["name"]) > 256:
                return None
            if any(type(player.get(key)) is not int or not -(2 ** 31) <= player[key] < 2 ** 31
                   for key in ("score", "ping")):
                return None
            players.append({key: player[key] for key in ("name", "score", "ping")})
        if total == 0 and players:
            return None
        rtt = body.get("rtt_ms")
        if rtt is not None and (type(rtt) is not int or not 0 <= rtt <= 60000):
            return None
        info["t6_counts_source"] = "local-relay"
        report.update({"rtt_ms": rtt, "info": info, "players": players})
        return report
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def check_t6(ip, port):
    """Query Plutonium without inferring humans or bots from roster ping values."""
    snapshot = t6_snapshot(ip, port)
    if snapshot is not None:
        return t6_server_rules(snapshot)
    offline = {"ip": ip, "port": port, "game": "t6", "online": False}
    # GameDig's Plutonium/Quake3 query terminates the command with NUL.
    rows, status_rtt = ask(ip, port, b"getstatus\0", tries=1, expected=b"statusResponse")
    status = t6_vars(rows)
    if t6_identity(status) is False:
        return offline
    nonce = secrets.token_hex(8)
    more, info_rtt = ask(ip, port, b"getinfo " + nonce.encode() + b"\0", tries=1, expected=b"infoResponse")
    info = t6_vars(more)
    # Some Plutonium builds omit challenge; reject a supplied mismatch, not absence.
    if t6_identity(info) is False or (info.get("challenge") and info["challenge"] != nonce):
        return offline
    if not status and not info:
        return offline
    if status.get("sv_running") == "0" or info.get("sv_running") == "0":
        return offline

    players = []
    complete_roster = bool(status)
    for row in rows[2:] if status else ():
        row = row.split(b"\0", 1)[0].strip()
        if not row:
            continue
        match = PLAYER.fullmatch(row)
        if not match or len(players) >= 128 or len(match.group(1)) > 11 or len(match.group(2)) > 11:
            complete_roster = False
            continue
        players.append({"score": int(match.group(1)), "ping": int(match.group(2)),
                        "name": match.group(3).decode("latin-1")})
    if status.get("mapname") and info.get("mapname") and status["mapname"] != info["mapname"]:
        # The map changed between queries; don't attach the previous map's roster.
        players, complete_roster = [], False

    def value(*keys):
        return next((source[key] for source in (info, status) for key in keys if source.get(key)), "")

    def count(*keys):
        return next((parsed for source in (info, status) for key in keys
                     if (parsed := t6_count(source.get(key))) is not None), None)

    result = dict(status)
    result.update(info)
    # Only this checker may populate the normalized count contract.
    for key in ("g_humanplayers", "t6_clients", "t6_bots", "t6_counts_source", "sv_maxclients"):
        result.pop(key, None)
    result.update({"sv_hostname": value("hostname", "sv_hostname"),
                   "g_gametype": value("gametype", "g_gametype"), "mapname": value("mapname"),
                   "fs_game": value("fs_game"), "t6_counts_source": "udp"})
    if not result["sv_hostname"] and not result["mapname"]:
        return offline  # A header or challenge by itself is not a server status.
    maximum = count("sv_maxclients", "maxclients")
    if maximum is not None:
        result["sv_maxclients"] = str(maximum)
    clients = count("clients")
    if clients is None and complete_roster:
        clients = len(players)
    if clients is not None:
        result["t6_clients"] = str(clients)
    humans = count("g_humanplayers")
    if humans is not None and (clients is None or humans <= clients):
        result["g_humanplayers"] = str(humans)
    if clients == 0:
        result.update({"g_humanplayers": "0", "t6_bots": "0"})
        players = []
    rtt = status_rtt if status else info_rtt
    return t6_server_rules({"ip": ip, "port": port, "game": "t6", "online": True, "rtt_ms": rtt,
                            "info": result, "players": players}, complete_roster=complete_roster)


_token = {"value": None, "until": 0.0}


def github_token():
    """The workflow's OIDC token, made out to dutymapper.com (reused for a minute: one banner
    drawing is nine uploads)."""
    if _token["value"] and time.time() < _token["until"]:
        return _token["value"]
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=" + urllib.parse.quote(SITE, safe="")
    req = urllib.request.Request(url, headers={"Authorization": "bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"], "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        _token["value"] = json.load(r)["value"]
    _token["until"] = time.time() + 60
    return _token["value"]


def call(method, path, body=None, content_type="application/json", signed=False):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = content_type
    if signed:
        headers["Authorization"] = "Bearer " + github_token()
    req = urllib.request.Request(SITE + path, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def looks(rep):
    """What a server's banners show: (map, mode, name -- or offline) and (player counts)."""
    if not rep["online"]:
        return f"{BANNER_STYLE}|offline", ""
    i = rep["info"]
    counts = f"{len(rep['players'])}|{i.get('g_humanplayers', '')}"
    if i.get("cod4x_counts_source") == "getinfo" and rep.get("game") == "cod4":
        counts = f"{i['cod4x_clients']}|{i['g_humanplayers']}|getinfo"
    if rep.get("game") == "iw4x":
        counts += f"|{i.get('iw4x_bots', '')}|{i.get('iw4x_counts_source', '')}"
    if rep.get("game") == "t6":
        counts += f"|{i.get('t6_clients', '')}|{i.get('t6_bots', '')}|{i.get('t6_counts_source', '')}"
    if rep.get("game") == "t4":  # a bot swapped for a person keeps the total the same
        counts += f"|{sum(p['ping'] != 999 for p in rep['players'])}"
    return f"{BANNER_STYLE}|{i.get('mapname', '')}|{i.get('g_gametype', '')}|{i.get('sv_hostname', '')}", counts


def stamp(iso):
    try:
        return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return 0.0


def draw(addr, sig):
    """Draws every banner for one server from its JSON (which has this round's report in it) and
    uploads them. sig is what they show, so the next run knows whether they need redrawing."""
    import banner  # Pillow is only needed for this part
    try:
        data = json.loads(call("GET", f"/servers/{addr}.json"))
        drawn = banner.draw_all(data, SITE)
    except Exception as err:
        print(f"  banners for {addr} failed:", err, file=sys.stderr)
        return False
    sent = 0
    for kind, png in drawn.items():
        try:
            call("POST", f"/api/servers/banner?server={urllib.parse.quote(addr)}&kind={kind}&sig={urllib.parse.quote(sig)}", png, "image/png", signed=True)
            sent += 1
        except Exception as err:
            print(f"  banner {kind} for {addr} failed:", err, file=sys.stderr)
    print(f"  banners for {addr}: {sent} of {len(drawn)} sent ({data.get('map')}, {data.get('players')} playing)")
    return sent > 0


def main():
    servers = json.loads(call("GET", "/api/servers/targets"))["servers"]
    if not servers:
        print("no servers to check")
        return
    # what each server's banners show right now and when they were drawn, as the site has it
    shown = {f"{s['ip']}:{s['port']}": {"sig": s.get("banner_sig") or "", "at": stamp(s.get("banner_at"))} for s in servers}
    start = time.monotonic()
    for n in range(ROUNDS):
        if n:  # a steady minute apart, however long the drawing took
            time.sleep(max(0.0, start + n * GAP - time.monotonic()))
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            reports = list(pool.map(lambda s: check(s["ip"], int(s["port"]), s.get("game", "cod4")), servers))
        for s, rep in zip(servers, reports):
            if rep is None:
                print(f"[{n + 1}/{ROUNDS}] {s['ip']}:{s['port']}: up, but its player list didn't arrive; keeping the last state")
        reports = [rep for rep in reports if rep is not None]
        for rep in reports:
            state = f"{len(rep['players'])} connected, {rep['info'].get('mapname')}" if rep["online"] else "no answer"
            if rep.get("game") == "cod4" and rep.get("info", {}).get("cod4x_counts_source") == "getinfo":
                state = f"{rep['info']['cod4x_clients']} connected, {rep['info']['mapname']} (getinfo only)"
            print(f"[{n + 1}/{ROUNDS}] {rep['ip']}:{rep['port']}: {state}")
        if DRY:
            print(json.dumps(reports, indent=1)[:3000])
            continue
        # "final": the site writes a server's full state only on a run's last round (or when its map, mode or
        # status changes), to stay inside D1's free 100,000 written rows a day
        body = {"reports": reports, "final": n == ROUNDS - 1}
        try:
            print("  reported:", call("POST", "/api/servers/report", json.dumps(body).encode(), signed=True).decode())
        except Exception as err:  # one failed post shouldn't end the run, but don't draw from old data
            print("  report failed:", err, file=sys.stderr)
            continue
        if os.environ.get("NO_BANNERS") == "1":
            continue
        last = n == ROUNDS - 1
        for rep in reports:
            addr = f"{rep['ip']}:{rep['port']}"
            look, counts = looks(rep)
            sig = f"{look}\n{counts}"
            was = shown.setdefault(addr, {"sig": "", "at": 0.0})
            # a new map, mode or status shows straight away; new player counts at the end of the run;
            # and nothing waits longer than REFRESH
            if look != was["sig"].split("\n")[0] or (last and sig != was["sig"]) or time.time() - was["at"] >= REFRESH:
                if draw(addr, sig):
                    was.update(sig=sig, at=time.time())


if __name__ == "__main__":
    main()



