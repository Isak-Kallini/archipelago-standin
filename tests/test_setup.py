"""Stage 5: everything set up from the web UI (connection, slot, uploaded files)."""
from __future__ import annotations

import asyncio
import io
import json
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from standin import room
from standin.config import Config
from standin.service import Service
from standin.web import create_app

from .conftest import PASSWORD
from .support import ABSENT, FINDER, MultiServer, apenv

H = {"X-Standin": "1"}
FIXTURES = Path(__file__).parent / "fixtures" / "players"


@pytest.fixture
async def blank(tmp_path: Path) -> AsyncIterator[tuple[Service, httpx.AsyncClient]]:
    """A service started with no slot setup at all, as in a fresh container."""
    svc = Service(Config(data_dir=tmp_path / "data"), client_kwargs={"reconnect_delay": (0.2, 1.0)})
    await svc.start()
    transport = httpx.ASGITransport(app=create_app(svc))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield svc, c
    finally:
        await svc.stop()


async def _upload(c: httpx.AsyncClient, kind: str, name: str, data: bytes, headers: dict = H) -> httpx.Response:
    return await c.post(f"/api/files/{kind}", params={"name": name}, content=data, headers=headers)


async def _wait_ready(svc: Service) -> None:
    await asyncio.wait_for(svc.client.synced.wait(), 30)
    await svc.tracker.refresh()
    assert svc.tracker.status == "ready", svc.tracker.error


async def test_fresh_service_waits_for_setup(blank) -> None:  # type: ignore[no-untyped-def]
    svc, c = blank
    status = (await c.get("/api/status")).json()
    assert status["configured"] is False and "Choose the slot to stand in for" in status["problems"]
    assert (await c.get("/api/locations")).status_code == 503
    view = (await c.get("/api/setup")).json()
    assert view["configured"] is False and view["files"] == {"players": [], "worlds": [], "spoilers": []}
    assert "TUNIC" in view["games"]


async def test_uploads_are_validated(blank) -> None:  # type: ignore[no-untyped-def]
    svc, c = blank
    yaml_bytes = (FIXTURES / "1_absent_tunic.yaml").read_bytes()
    assert (await _upload(c, "players", "a.yaml", yaml_bytes, headers={})).status_code == 403
    for name in ("../escape.yaml", ".hidden.yaml", "a/b.yaml", "player.txt"):
        r = await _upload(c, "players", name, yaml_bytes)
        assert r.status_code == 400, name
    assert (await _upload(c, "players", "bad.yaml", b"name: [unclosed")).status_code == 400
    assert (await _upload(c, "players", "nogame.yaml", b"name: X\n")).status_code == 400
    assert (await _upload(c, "worlds", "x.apworld", b"not a zip")).status_code == 400
    assert (await _upload(c, "spoilers", "s.txt", b"hello")).status_code == 400

    r = await _upload(c, "players", "fox.yaml", yaml_bytes)
    assert r.status_code == 200 and r.json()["players"] == [{"name": ABSENT, "games": ["TUNIC"]}]
    assert not (svc.files.root.parent / "escape.yaml").exists()
    files = (await c.get("/api/setup")).json()["files"]["players"]
    assert [f["name"] for f in files] == ["fox.yaml"] and files[0]["in_use"] is False
    assert (await c.delete("/api/files/players/fox.yaml", headers=H)).status_code == 200
    assert (await c.get("/api/setup")).json()["files"]["players"] == []


async def test_set_up_connect_and_change_slot(blank, server: MultiServer) -> None:  # type: ignore[no-untyped-def]
    svc, c = blank
    await _upload(c, "players", "fox.yaml", (FIXTURES / "1_absent_tunic.yaml").read_bytes())
    r = await c.post("/api/setup", json={"server": "not a server!"}, headers=H)
    assert r.status_code == 400
    r = await c.post("/api/setup", json={"player_file": "missing.yaml"}, headers=H)
    assert r.status_code == 400 and "not been uploaded" in r.json()["detail"]

    # Game comes from the player file.
    r = await c.post("/api/setup", json={"server": server.address, "slot": ABSENT, "password": PASSWORD,
                                         "player_file": "fox.yaml"}, headers=H)
    assert r.status_code == 200, r.text
    view = r.json()
    assert view["configured"] and view["problems"] == []
    assert view["setup"]["password_set"] is True and PASSWORD not in json.dumps(view)
    assert view["files"]["players"][0]["in_use"] is True
    await _wait_ready(svc)
    status = (await c.get("/api/status")).json()
    assert status["slot"] == ABSENT and status["game"] == "TUNIC" and status["logic"]["status"] == "ready"
    assert (await c.delete("/api/files/players/fox.yaml", headers=H)).status_code == 409

    # Logic-only change: no reconnect, logic rebuilt. Password None keeps the saved one.
    client = svc.client
    r = await c.post("/api/setup", json={"option_overrides": "{}", "password": None}, headers=H)
    assert r.status_code == 200 and svc.client is client
    await svc.tracker.refresh()
    assert svc.tracker.status == "ready"

    # Go live with auto mode on, then switch slots: both are reset for the new slot.
    await c.post("/api/settings", json={"dry_run": False}, headers=H)
    await c.post("/api/auto", json={"enabled": True}, headers=H)
    r = await c.post("/api/setup", json={"slot": FINDER, "game": "ChecksFinder", "player_file": None}, headers=H)
    assert r.status_code == 200, r.text
    assert svc.client is not client
    await asyncio.wait_for(svc.client.synced.wait(), 30)
    status = (await c.get("/api/status")).json()
    assert status["slot"] == FINDER and status["dry_run"] is True and status["auto"]["enabled"] is False

    # Survives a restart of the service (saved setup, no config file).
    await svc.stop()
    again = Service(Config(data_dir=svc.base_config.data_dir))
    await again.start()
    try:
        await asyncio.wait_for(again.client.synced.wait(), 30)
        assert again.config.slot == FINDER and again.config.password == PASSWORD
    finally:
        await again.stop()



async def test_config_file_seeds_setup_once(server: MultiServer, tmp_path: Path) -> None:
    yaml_path = FIXTURES / "1_absent_tunic.yaml"
    cfg = Config(server=server.address, slot=ABSENT, password=PASSWORD, player_yaml=yaml_path,
                 data_dir=tmp_path / "data")
    svc = Service(cfg)
    assert svc.setup.setup.player_file == "1_absent_tunic.yaml"
    assert svc.files.exists("players", "1_absent_tunic.yaml") and svc.config.game == "TUNIC"
    svc.store.close()


def _apworld(world_dir: str, name: str) -> bytes:
    src = apenv.init() / "worlds" / world_dir
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for f in src.rglob("*.py"):
            z.write(f, f"{name}/{f.relative_to(src)}")
        z.writestr(f"{name}/archipelago.json", json.dumps({"game": "ChecksFinder", "world_version": "1.2.3"}))
    return buf.getvalue()


async def test_apworld_upload(blank) -> None:  # type: ignore[no-untyped-def]
    svc, c = blank
    r = await _upload(c, "worlds", "wrongname.apworld", _apworld("checksfinder", "checksfinder"))
    assert r.status_code == 400 and "keep the file's original name" in r.json()["detail"]
    r = await _upload(c, "worlds", "checksfinder.apworld", _apworld("checksfinder", "checksfinder"))
    assert r.status_code == 200 and r.json()["game"] == "ChecksFinder" and r.json()["world_version"] == "1.2.3"
    r = await c.post("/api/setup", json={"apworlds": ["checksfinder.apworld"]}, headers=H)
    assert r.status_code == 200
    world = r.json()["files"]["worlds"][0]
    assert world["in_use"] and world["load"]["status"] in ("builtin", "superseded")
    assert world["load"]["message"]


async def test_room_lookup_reads_status_only(blank, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    svc, c = blank
    fetched = []

    def fake_get(url: str, timeout: float = 20.0) -> bytes:
        fetched.append(url)
        return json.dumps({"players": [["Wanderer", "EldenRing"], ["Other", "TUNIC"]], "last_port": 50123}).encode()
    monkeypatch.setattr(room, "_get", fake_get)
    r = await c.post("/api/setup/room", json={"room_url": "https://archipelago.gg/room/AbC-12"}, headers=H)
    assert r.status_code == 200
    assert r.json() == {"players": [{"name": "Wanderer", "game": "EldenRing"}, {"name": "Other", "game": "TUNIC"}],
                        "server": "archipelago.gg:50123"}
    assert fetched == ["https://archipelago.gg/api/room_status/AbC-12"]  # no page visit, no join
    r = await c.post("/api/setup/room", json={"room_url": "https://example.com/nope"}, headers=H)
    assert r.status_code == 400


async def test_restart_request(blank) -> None:  # type: ignore[no-untyped-def]
    svc, c = blank
    assert (await c.post("/api/restart", headers=H)).json() == {"restarting": True}
    assert svc.restart_requested.is_set()
    assert (await c.get("/healthz")).json() == {"status": "ok"}
