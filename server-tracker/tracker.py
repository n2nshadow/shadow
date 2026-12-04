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


def check(ip, port, game="cod4"):
    if game == "iw4x":
        return check_iw4x(ip, port)
    lines, rtt = ask(ip, port, b"getstatus")
    if not lines or len(lines) < 2:
        return {"ip": ip, "port": port, "online": False}
    info = cvars(lines[1])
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
    if rep.get("game") == "iw4x":
        counts += f"|{i.get('iw4x_bots', '')}|{i.get('iw4x_counts_source', '')}"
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
        for rep in reports:
            state = f"{len(rep['players'])} connected, {rep['info'].get('mapname')}" if rep["online"] else "no answer"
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


