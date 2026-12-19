# Notes for AI agents

Read `README.md` first for what this tool does. This file covers what you need to work on it
safely.

## Safety rules (the important part)

This tool can check locations in other people's live multiworlds, and a check can't be undone.

- **Never send locations to a real multiworld** (archipelago.gg or any server you didn't start)
  while developing or testing. Test against the local MultiServer that the test suite starts.
- **Connecting to a real room is visible.** The server announces the join to every player. Ask
  before connecting, even read-only (`scout`). Looking up a room's slots
  (`room.room_players`, the Setup page's "Find slots") only reads the room status API and
  doesn't connect.
- **Keep these invariants.** Tests and reviewers rely on them:
  - The client only ever sends `Connect`, `GetDataPackage`, `LocationScouts`, `LocationChecks`
    and `Sync` (enforced in `client.py`). Never send `StatusUpdate` (goal) or `Say`
    (`!release`, `!collect`).
  - `LocationScouts` always use `create_as_hint: 0`, because scouting must not create hints.
  - `LocationChecks` only contain ids from the slot's own missing locations.
  - Connect as a normal game client: the real game name and no `Tracker`/`TextOnly`/`HintGame`
    tags. Those tags make the server refuse checks.
  - Dry run is on by default. Switching slot or room turns it back on and pauses auto mode.
  - Every send is logged before it goes out, and manual sends go through a preview that is
    used once. Log rows end as `sent`, `dry_run`, `failed` (nothing went out) or
    `unconfirmed` (it went out, but the server didn't confirm it, so it may have been applied).
    A row stays `pending` only if the process died mid-send.
- **Some tests guard these rules.** `tests/test_project.py` and
  `test_only_sends_what_a_plain_game_client_sends` fail if the command allowlist, the Connect
  message or the pinned versions drift. If one fails, fix the code or ask the owner. Don't
  loosen the test to make it pass.
- **Never commit** `config.yaml`, `data/`, `players/` or `worlds/` (all git-ignored). They
  hold room passwords, personal player files and third-party apworlds. Before committing, check
  that staged files contain no room ids, slot names or passwords from them.

## Layout

```
standin/
  apenv.py     find and import the Archipelago checkout (vendor/Archipelago, or AP_PATH)
  client.py    WebSocket protocol client: connect, scout, send, reconnect, resync
  state.py     slot state the client keeps (missing, checked, received, scouts, players)
  room.py      archipelago.gg room link -> current server address and slot list
  logic.py     rebuild the slot's world with AP's world code; spheres; send plans
  tracker.py   keeps logic up to date as items and checks arrive
  sender.py    previews, dry run, sending, send log
  auto.py      auto mode (timed sphere-0 sends, strategies, caps)
  store.py     SQLite: send log and settings
  files.py     uploaded player YAMLs, apworlds and spoilers (validated)
  setup.py     the slot setup edited on the Setup page
  service.py   wires it together; a "session" is replaced when the setup changes
  web.py       FastAPI app: JSON API, server-sent events, static UI
  static/      the web UI: plain HTML, CSS and JS, no build step
tests/         pytest; support.py generates a multiworld and runs a local MultiServer
.github/workflows/ci.yml   lint + tests on Python 3.12 and 3.13, and a Docker build
vendor/Archipelago   git submodule pinned to AP 0.6.8 (don't edit it)
```

## Commands

```sh
.venv/bin/python -m pytest                    # full suite, about a minute
.venv/bin/python -m pytest tests/test_auto.py # one file
.venv/bin/python -m pyflakes standin tests    # lint
.venv/bin/python -m standin serve -c <config> # run the service locally
podman build -t archipelago-standin .         # or docker build
```

Setup is in README.md under "Running without Docker". `requirements-dev.txt` has the test and
lint tools. Run lint and the full suite before every commit; CI runs the same commands.

The first test run generates a 3-player multiworld (TUNIC as the absent slot, APQuest,
ChecksFinder) with AP's `Generate.py`. Generation and the server run in subprocesses with
`SKIP_REQUIREMENTS_UPDATE=1`. Without it, AP asks to install GUI packages and hangs.

## Things that bite

- **AP is not a pip package.** Import AP modules only after `apenv.init()`. It also turns off
  AP's host.yaml autosave, which otherwise asserts under pytest. In the service, AP's writable
  "user path" is moved to `<data_dir>/archipelago` so the checkout can stay read-only (it is
  read-only in Docker).
- **Worlds are process-global.** A game can be registered only once per process. `logic.py`
  loads uploaded apworlds from private copies keyed by content hash. Replacing an apworld for an
  already loaded game needs a restart (`POST /api/restart` re-execs the process in place).
- **No game-specific logic.** Logic comes from AP's world code, using Universal Tracker's
  regeneration hooks (`interpret_slot_data`, `ut_can_gen_without_yaml`,
  `re_gen_passthrough`), with a YAML fallback. Some worlds import UT's version module while
  regenerating; `logic.py` provides a minimal stand-in for it. Don't depend on UT internals.
- **Sphere semantics** (decided with the user):
  - Sphere 0 is in logic now.
  - Sphere n+1 is reachable after collecting this slot's own items from spheres up to n.
  - Items from other worlds count only once received.
  - Sending sphere N also sends spheres 0 to N-1.
  - Auto mode only sends sphere 0.
- **Version matching.** The multiworld must be generated with the same AP version the service
  runs: 0.6.8 in the submodule, `requirements-ap.txt` and the Dockerfile's `AP_VERSION`. Bump
  all three together (`tests/test_project.py` checks this). Packages pinned in both
  `requirements.txt` and `requirements-ap.txt` must have the same version.
- **Logging is process-wide.** AP logs through the root logger, so `logic.py` quietens it with
  `_quiet_logging()` while generating. Use that and don't set the root level yourself:
  builds and apworld loads overlap on different threads.
- **Threads.** AP world objects aren't thread-safe. Logic work runs in worker threads through
  `LogicTracker` (one at a time, under its lock), and world registration is under
  `logic._worlds_lock`. Everything else runs on the asyncio loop.

## Web UI conventions

- Server data goes into the page with `textContent` or the `el()` helper, never `innerHTML`.
  Location, item and player names come from other people's YAMLs and apworlds.
- Requests that change state are POST/DELETE and need the `X-Standin: 1` header, which acts as
  the CSRF guard. Keep it on new endpoints (`Depends(guard)` in `web.py`).
- The design is a nautical chart: spheres are depth bands, "blocked" is hatched land, live mode
  is buoy red. Colours are CSS variables at the top of `app.css`. Item colours follow AP's
  classification colours.
- Check UI changes in a real browser at desktop and phone widths before calling them done.

## Working style the owner expects

- Commit as you go, with clear messages. Don't push unless asked.
- For bigger features, write a short plan and get it approved before building.
- Report honestly: say what was tested and how, and what wasn't.
