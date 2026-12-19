"""Stage 3: HTTP API, previews, dry run, send log, auth, live updates."""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from standin.service import Service
from standin.web import create_app

from .conftest import make_config
from .support import BUDDY, MultiServer, free_port

H = {"X-Standin": "1"}


async def _start(service: Service) -> None:
    await service.start()
    await asyncio.wait_for(service.client.synced.wait(), 30)
    await service.tracker.refresh()
    assert service.tracker.status == "ready", service.tracker.error


@contextlib.asynccontextmanager
async def _service(server: MultiServer, tmp_path: Path, **overrides) -> AsyncIterator[Service]:
    svc = Service(make_config(server, tmp_path, **overrides), client_kwargs={"reconnect_delay": (0.2, 1.0)})
    try:
        await _start(svc)
        yield svc
    finally:
        await svc.stop()


@pytest.fixture
async def svc(server: MultiServer, tmp_path: Path) -> AsyncIterator[Service]:
    async with _service(server, tmp_path) as s:
        yield s


@pytest.fixture
async def http(svc: Service) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(svc))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_pages_and_reads(http: httpx.AsyncClient, svc: Service) -> None:
    r = await http.get("/")
    assert r.status_code == 200 and "Stand-in" in r.text
    assert (await http.get("/static/app.js")).status_code == 200
    status = (await http.get("/api/status")).json()
    assert status["synced"] and status["dry_run"] is True and status["logic"]["status"] == "ready"
    assert status["logic"]["spheres"]["0"] > 0 and status["logic"]["blocked"] > 0
    rows = (await http.get("/api/locations")).json()["rows"]
    assert len(rows) == status["counts"]["missing"]
    assert {"location", "item", "receiver", "classification", "sphere", "logic"} <= rows[0].keys()
    players = (await http.get("/api/players")).json()
    assert [p["name"] for p in players if p["is_me"]] == [svc.config.slot]


async def test_posts_need_the_header(http: httpx.AsyncClient) -> None:
    r = await http.post("/api/settings", json={"dry_run": False})
    assert r.status_code == 403
    r = await http.post("/api/preview", json={"kind": "sphere", "sphere": 0})
    assert r.status_code == 403


async def test_password(server: MultiServer, tmp_path: Path) -> None:
    async with _service(server, tmp_path, web_password="s3cret") as svc:
        transport = httpx.ASGITransport(app=create_app(svc))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            assert (await c.get("/api/status")).status_code == 401
            assert (await c.get("/", auth=("x", "wrong"))).status_code == 401
            assert (await c.get("/api/status", auth=("anyone", "s3cret"))).status_code == 200


async def test_dry_run_logs_but_sends_nothing(http: httpx.AsyncClient, svc: Service, server: MultiServer) -> None:
    ev = svc.tracker.evaluation
    loc = min(ev.in_logic)
    p = (await http.post("/api/preview", json={"kind": "manual", "location_id": loc}, headers=H)).json()
    assert p["dry_run"] and p["summary"]["count"] == 1
    assert any("dry run" in w for w in p["warnings"])
    r = (await http.post("/api/execute", json={"preview_id": p["id"]}, headers=H)).json()
    assert r["status"] == "dry_run"
    assert loc in svc.client.state.missing
    log = (await http.get("/api/log")).json()
    assert log[0]["location_id"] == loc and log[0]["status"] == "dry_run" and log[0]["source"] == "manual"
    assert log[0]["sphere"] == 0 and log[0]["item"] and log[0]["receiver"]
    # previews are single use
    again = await http.post("/api/execute", json={"preview_id": p["id"]}, headers=H)
    assert again.status_code == 409 and "preview again" in again.json()["detail"]


async def test_live_sphere_send(http: httpx.AsyncClient, svc: Service) -> None:
    assert (await http.post("/api/settings", json={"dry_run": False}, headers=H)).json() == {"dry_run": False}
    in_logic = set(svc.tracker.evaluation.in_logic)
    p = (await http.post("/api/preview", json={"kind": "sphere", "sphere": 0}, headers=H)).json()
    assert {r["location_id"] for r in p["rows"]} == in_logic and not p["dry_run"]
    r = (await http.post("/api/execute", json={"preview_id": p["id"]}, headers=H)).json()
    assert r["status"] == "sent" and r["count"] == len(in_logic)
    assert not in_logic & svc.client.state.missing
    log = (await http.get("/api/log")).json()
    assert {e["location_id"] for e in log if e["status"] == "sent"} == in_logic
    assert all(e["source"] == "sphere" for e in log)
    status = (await http.get("/api/status")).json()
    assert status["counts"]["checked"] == len(in_logic)


async def test_preview_goes_stale(http: httpx.AsyncClient, svc: Service) -> None:
    loc = min(svc.tracker.evaluation.in_logic)
    p = (await http.post("/api/preview", json={"kind": "manual", "location_id": loc}, headers=H)).json()
    await http.post("/api/settings", json={"dry_run": False}, headers=H)
    r = await http.post("/api/execute", json={"preview_id": p["id"]}, headers=H)
    assert r.status_code == 409 and "dry run was switched" in r.json()["detail"]

    p = (await http.post("/api/preview", json={"kind": "manual", "location_id": loc}, headers=H)).json()
    await svc.client.send_checks([loc])  # checked by someone/something else meanwhile
    r = await http.post("/api/execute", json={"preview_id": p["id"]}, headers=H)
    assert r.status_code == 409 and "checked since the preview" in r.json()["detail"]
    r = await http.post("/api/preview", json={"kind": "manual", "location_id": loc}, headers=H)
    assert r.status_code == 409  # no longer a missing location


async def test_out_of_logic_manual_send_warns(http: httpx.AsyncClient, svc: Service) -> None:
    ev = svc.tracker.evaluation
    blocked = min(ev.unreachable)
    later = min(loc for loc, s in ev.sphere.items() if s > 0)
    p = (await http.post("/api/preview", json={"kind": "manual", "location_id": blocked}, headers=H)).json()
    assert any("blocked" in w for w in p["warnings"])
    p = (await http.post("/api/preview", json={"kind": "manual", "location_id": later}, headers=H)).json()
    assert any("not in logic" in w for w in p["warnings"])
    r = await http.post("/api/preview", json={"kind": "manual", "location_id": 42}, headers=H)
    assert r.status_code == 409


async def test_unblock_flow(http: httpx.AsyncClient, svc: Service) -> None:
    buddy = next(p for p in (await http.get("/api/players")).json() if p["name"] == BUDDY)
    options = (await http.get(f"/api/unblock/{buddy['slot']}")).json()
    assert options and options[0]["plan"][-1] == options[0]["target"]
    target = options[-1]["target"]["location_id"]
    p = (await http.post("/api/preview", json={"kind": "unblock", "location_id": target}, headers=H)).json()
    assert [r["location_id"] for r in p["rows"]] == [r["location_id"] for r in options[-1]["plan"]]
    assert (await http.get("/api/unblock/999")).status_code == 404


async def test_dry_run_setting_persists(server: MultiServer, tmp_path: Path) -> None:
    async with _service(server, tmp_path) as svc:
        assert svc.sender.dry_run is True
        svc.sender.set_dry_run(False)
    async with _service(server, tmp_path) as svc:
        assert svc.sender.dry_run is False


async def test_event_stream_over_real_http(svc: Service) -> None:
    import uvicorn
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(svc), host="127.0.0.1", port=port, log_level="error"))
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.05)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10) as c:
            async with c.stream("GET", "/api/events") as resp:
                lines = resp.aiter_lines()
                first = await asyncio.wait_for(anext(lines), 5)
                assert first.startswith("event: change")
                await anext(lines)  # data line
                await anext(lines)  # blank
                await c.post("/api/settings", json={"dry_run": True}, headers=H)
                nxt = await asyncio.wait_for(anext(lines), 5)
                assert nxt.startswith("event: change")
    finally:
        server.should_exit = True
        await task
