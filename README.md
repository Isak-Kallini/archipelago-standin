# archipelago-standin

A stand-in for a player who can't make it to an [Archipelago](https://archipelago.gg) multiworld.

It joins the multiworld as the absent player's slot, works out which of their locations would be
reachable in a real playthrough, and checks them for you. You can do it by hand, a sphere at a
time, or slowly and automatically. It's a gentler alternative to `!release`: the other players
get their items in a believable order instead of all at once.

> [!WARNING]
> This project is entirely vibe-coded: it was written by an AI (Claude) and reviewed only by
> trying it out, not line by line. It has tests, but expect rough edges. Keep dry run on until
> you trust what it would send, and use it at your own risk.

## Getting started

Run it with Docker (or `podman-compose`):

```sh
git clone https://github.com/isak-kallini/archipelago-standin.git
cd archipelago-standin
docker compose up -d --build
```

Open `http://<your-server>:8080` and fill in the Setup page:

1. Paste the room link, choose **Find slots** and pick the player you're standing in for.
2. Upload their player YAML, plus an apworld if their game doesn't ship with Archipelago.
3. Choose **Save and connect**.

Everything is saved in a Docker volume, so it survives restarts and updates.

## What you can do

- **See every missing location**, with the item it holds, who it's for, and how deep in logic
  it is. Sphere 0 is reachable now. Each sphere after that opens up as the slot finds its own
  items. "Blocked" means it's waiting on items in someone else's world.
- **Send locations by hand**: one at a time, everything up to a sphere, or the shortest route
  to an item another player is stuck on.
- **Turn on auto mode** to play like a slow, steady player. It checks one reachable location
  every so often, with hourly and daily limits.

Every send is previewed before it happens. **Dry run is on by default**: sends are only logged
until you switch it off. Switching to another slot turns dry run back on and pauses auto mode.

## Good to know

- **Use the same Archipelago version as the multiworld.** The image uses 0.6.8. For another version,
  change the `AP_VERSION` build argument in the `Dockerfile`.
- **Set a password if others can reach the page.** Put `STANDIN_WEB_PASSWORD=…` in a `.env`
  file next to `compose.yaml`. Anyone with access can send locations and upload apworlds, and
  an apworld is code that runs on your server.
- **Connecting is visible to others.** The server tells everyone when the slot joins. Finding
  slots from a room link doesn't connect, so it isn't announced.
- **Some apworld changes need a restart.** Replacing an apworld for a game that's already
  loaded needs one. The Setup page offers a restart button. Apworlds that need extra Python
  packages aren't supported.

## How logic works

The slot's world is rebuilt using the game's own Archipelago code, the same way Universal
Tracker does it:

- **Games that can rebuild from the server's slot data** (TUNIC, for example) give
  exact logic, including things like entrance randomizer layouts.
- **Other games are rebuilt from the player's YAML.** Options that were `random` in the YAML
  need their rolled values. Upload the spoiler log or set them under "Option overrides",
  otherwise logic is marked as approximate.

If the rebuilt world doesn't match the server's locations (wrong YAML or apworld version),
logic is turned off and the page explains what doesn't match.

## Running without Docker

Requires Python 3.12 or 3.13.

```sh
git clone --recursive https://github.com/isak-kallini/archipelago-standin.git
cd archipelago-standin
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-ap.txt -r requirements.txt -r requirements-dev.txt
(cd vendor/Archipelago && ../../.venv/bin/cythonize -b -i _speedups.pyx)
.venv/bin/python -m standin serve        # web UI on http://127.0.0.1:8080
```

Archipelago is included as a git submodule in `vendor/Archipelago`. Settings like the port,
data folder and web password can go in `config.yaml` (see `config.example.yaml`) or in
environment variables such as `STANDIN_WEB_PASSWORD`.

There are also two command-line tools that use the slot settings in `config.yaml`:

```sh
.venv/bin/python -m standin scout -c config.yaml   # list missing locations and exit
.venv/bin/python -m standin watch -c config.yaml   # stay connected and log what happens
```

## Tests

```sh
.venv/bin/python -m pytest
.venv/bin/python -m pyflakes standin tests   # lint
```

The tests generate a small three-player multiworld and run it on a real local Archipelago
server. CI runs both on every push and pull request.

If you're changing the code (yourself or with an AI agent), read [AGENTS.md](AGENTS.md) first.
It lists the safety rules the tool must keep.

## License

MIT, see [LICENSE](LICENSE). Archipelago itself is MIT-licensed by its own authors.
