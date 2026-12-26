# DutyMapper server tracker

Live status, banners and a widget for game servers on [dutymapper.com/servers](https://dutymapper.com/servers).

Call of Duty servers only answer their status query over UDP, and the website (Cloudflare Workers)
can't send UDP. So this GitHub Action does the asking:

1. `tracker.py` gets the server list from `https://dutymapper.com/api/servers/targets`.
2. It asks each server for its status (`getstatus` and `getinfo`, the same packets the in-game server
   browser sends), four times, a minute apart.
3. It posts each round to `https://dutymapper.com/api/servers/report`.
4. `banner.py` draws the banners (eight sizes, plus a picture of the website widget for forums) from
   the server's `/servers/<ip>:<port>.json` and uploads them: within a minute when a server's map,
   mode or status changes, with new player counts at the end of each run, and at least every 10
   minutes. Every upload is a storage write, so they aren't redrawn every minute regardless.

Each run of the workflow (`.github/workflows/server-tracker.yml`) takes about 4 minutes, and its
last step starts the next run, so the site hears from every server about once a minute. A second,
small job (`watch`) then waits until that next run's checks have really started, and starts another
if GitHub drops it: GitHub sometimes accepts a run and then fails to start it (2026-11-09, 11-11 and
11-12), and before the watch the checks stopped for hours each time. GitHub's own schedule only
restarts the chain if it ever stops: on its own it runs hours late (on 2026-10-16, about every 4
hours).

To stop the tracker, disable the workflow in the Actions tab. To restart it, open the workflow
there and click "Run workflow".

## No passwords

Every request to dutymapper.com carries the OIDC token GitHub signs for each run. The site checks
GitHub's signature, and that the token belongs to this repo's `server-tracker.yml` on `master`.
Nothing else can post. There's no secret to set, leak or rotate.

## Servers

Servers are added and removed on dutymapper.com under Admin → Servers. Nothing here needs editing.

## Try it locally

```
python tracker.py --dry-run
```

This asks the servers and prints what it heard, without posting anything.

## Keep-alive

GitHub switches off scheduled workflows in repos that go 60 days without a commit. Every 50 days
the workflow updates `keepalive.txt` to keep itself running.

## IW4x / Modern Warfare 2

Choose IW4x when adding an MW2 server under Admin → Servers. The target list includes
the game so the checker can use the correct query protocol. CoD4 servers keep their
existing handling.

IW4x replies are checked against the queried UDP endpoint and a random challenge.
The checker reads getinfo and getstatus (including the required command separator),
then uses the public HTTP /info endpoint on the same port when available for exact
human/bot counts. If TCP status is unavailable, UDP still supplies live status, map
and active players; its combined bots/spectators count is shown separately.

The tracker labels MW2 separately and never attaches a CoD4 map link or image just
because a map filename matches. Status history and banners use the same signed
reporting workflow as the existing trackers.

Run the mocked protocol regression checks without network access:

```
cd server-tracker
python -m unittest test_tracker -v
```

## Plutonium T6 / Black Ops II

Choose Black Ops II / Plutonium T6 when adding a server. The checker queries the
specified UDP endpoint with Quake3-style getstatus, then getinfo where available,
and validates response headers and any returned game identity. An unanswered
server is reported offline and continues to be checked by the existing workflow.

The XI BO2 server blocks non-local getstatus/getinfo queries. For the registered
158.69.3.22:28962 endpoint, the checker first reads the public status-only snapshot
at `https://panel.xtremeidiots.net/server-status/bo2.json`. XI's existing loopback
relay obtains the actual game response; a restricted service refreshes the JSON
every 30 seconds. Only public game fields and the returned player roster are
included. RCON, the private admin interface, keys and raw getinfo fields are never
exposed. The checker pins the URL/address, refuses redirects and oversized or
malformed snapshots, and rejects snapshots older than 90 seconds. Generic T6
servers retain direct UDP querying. Final reports still require GitHub OIDC.

The site keeps BO2 artwork and future map files separate from CoD4 and IW4x.
The BO2 game section is `/clients/t6`; custom map downloads are not enabled yet.

T6 player totals are shown as connected clients when the server does not identify
the human/bot split. Zero ping is not treated as proof that a player is a bot.
Unknown human counts do not produce a human-player graph or leaderboard entries.
The same distinction is used by the JSON API, embedded widgets and image banners.

For XI's BO2 server at `158.69.3.22:28962`, the server owner confirmed that bot names
start with `[3arc]`. The checker applies that rule only to this endpoint, ignoring
name colors, surrounding whitespace and letter case. A name containing `[3arc]`
elsewhere is not classified as a bot. Human/bot totals are calculated only when
the returned roster matches the connected count and is not marked incomplete.
Partial rosters retain individual bot labels without guessing the missing totals.
The loopback status producer and other T6 servers keep their existing behavior.


## Plutonium T4 / World at War

Choose World at War / Plutonium T4 when adding a server. The checker asks the game
endpoint directly (getstatus with a nonce) and checks the returned game name. Bots
answer with ping 999, which is how the site tells them from people. If the server is
up but its player list does not arrive, that round is skipped, so the site keeps the
last state instead of showing the server as offline or empty.
