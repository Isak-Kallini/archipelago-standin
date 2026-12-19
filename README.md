# archipelago-standin

Connects to an Archipelago multiworld **as** an absent player's slot, works out which of
their locations are in logic, and sends them in a controlled way (instead of `!release`).

Status: **stage 5 done** (protocol client + scouting, logic + spheres, web UI, auto mode,
setup in the web UI, Docker).

## Run it on a server (Docker)

```sh
git clone https://github.com/<you>/archipelago-standin.git && cd archipelago-standin
docker compose up -d --build          # or: podman-compose up -d --build
```

Open `http://<server>:8080`. The Setup page opens until the slot is set up:

1. Paste the room link and choose **Find slots**. This reads the room's player list without
   joining the room. Pick the slot to stand in for. Or give a server address, slot name and game.
2. Upload the slot's player YAML and any apworlds the game needs (games that ship with
   Archipelago need none). Picking a slot preselects the files that match it.
3. **Save and connect**. Everything is kept in the `standin-data` volume and survives restarts
   and image rebuilds.

The image clones Archipelago at build time (`AP_VERSION` build arg, default 0.6.8). It must
match the version the multiworld was generated with. Set `STANDIN_WEB_PASSWORD` (in `.env` or the
compose file) if anyone but you can reach the port: the UI can send locations, and uploaded
apworlds are code that runs in the service. To add it to an existing compose stack, copy the
`standin` service and its volume from `compose.yaml`.

Apworlds load while the service runs. An apworld for a game that is already loaded (another
version of it, or a game built into Archipelago) needs a restart, which the Setup page offers.
Apworlds that need extra Python packages are not supported.

## How logic works

The slot's world is rebuilt with Archipelago's own world code (generation up to, not
including, fill) and evaluated with a `CollectionState` holding what the slot has received.

- **slot_data mode** (exact): worlds that support Universal Tracker's regeneration hooks
  (`interpret_slot_data` / `ut_can_gen_without_yaml`, e.g. TUNIC) rebuild from the server's
  slot_data, including things options can't reproduce (entrance pairings etc.). No YAML needed.
- **yaml mode** (fallback): the player's YAML is rolled; options that were `random` need their
  rolled values via `spoiler:` or `option_overrides:`, otherwise logic is marked APPROXIMATE.
- The rebuilt location ids must cover the server's list for the slot, or logic is disabled with
  an error listing the differences (wrong options / apworld version).

Spheres: sphere 0 = in logic now; sphere n+1 = reachable after also collecting this slot's own
items from spheres ≤ n. "blocked" = needs items that are still in other players' worlds.

## Setup (dev)

```sh
git clone --depth 1 --branch 0.6.8 https://github.com/ArchipelagoMW/Archipelago.git vendor/Archipelago
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-ap.txt -r requirements.txt -r requirements-dev.txt
(cd vendor/Archipelago && ../../.venv/bin/cythonize -b -i _speedups.pyx)   # needed by the test MultiServer
```

`AP_PATH` (or `ap_path` in the config) points at another AP checkout if needed. AP must
match the multiworld's version (0.6.8 here); Python 3.12 or 3.13.

## Use without Docker

```sh
cp config.example.yaml config.yaml   # optional for serve: only startup settings are needed
.venv/bin/python -m standin scout -c config.yaml          # missing locations: sphere, item, receiver
.venv/bin/python -m standin scout -c config.yaml --json
.venv/bin/python -m standin watch -c config.yaml          # stay connected, reconnect on drops
.venv/bin/python -m standin serve -c config.yaml          # the service + web UI (http://127.0.0.1:8080)
```

With `serve`, the slot setup (room, slot, password, files) is done on the web UI's Setup page
and saved in `data_dir`. Slot settings in `config.yaml` only fill in the setup the first time.
`scout` and `watch` read them from `config.yaml` directly.

The web UI lists every missing location with its sphere, item and receiver (filter/sort on all
of them), sends a single location, everything through sphere N, or the shortest in-logic plan
that unblocks a chosen player. Every send is previewed first and confirmed. Dry run (on by
default, persisted) logs instead of sending. Everything is logged in `data_dir/standin.sqlite3`.

### Auto mode

Simulates a slow, steady player: every *interval* (± jitter) it sends one location that is
in logic **now** (sphere 0), never deeper. Pick which one by:

- **Earliest in a normal playthrough**: lowest sphere when holding only the starting
  inventory, then whatever has been in logic longest.
- **Progression for other players first**: helps others along; falls back to the above.
- **Any, at random**.

Locations the world marks as excluded (they never hold progression) are used only when
nothing else is in logic, never, or like any other, as you choose. Hourly and 24-hour caps
are rolling windows. Auto mode holds (without losing its place) while disconnected, while
logic is unavailable, and while logic is approximate unless you allow that; it pauses itself
after three failed sends. Settings and the on/off state survive restarts; after a restart it
waits a fresh interval before sending. Dry run applies to auto mode too.

Set `web_password` (HTTP Basic, any username) if the port is reachable by anyone but you;
`web_host: 0.0.0.0` to listen beyond localhost. Every setting can also come from the
environment as `STANDIN_<NAME>` (e.g. `STANDIN_WEB_PASSWORD`, `STANDIN_DATA_DIR`).

Changing the slot or room in Setup turns dry run back on and pauses auto mode.

`scout` sends nothing, but the server does announce "<slot> playing <game> has joined" to everyone.

## Tests

```sh
.venv/bin/python -m pytest
```

Generates a fixed 3-slot multiworld (TUNIC with entrance rando = absent slot, APQuest,
ChecksFinder) and runs a real local MultiServer.
