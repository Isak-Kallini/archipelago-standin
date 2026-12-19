"""HTTP API + static single-page UI.

All state-changing requests are JSON POSTs that must carry ``X-Standin: 1``; browsers
cannot add that header cross-origin without a CORS preflight (which we never allow), so
other sites cannot trigger sends. Optional HTTP Basic auth via ``web_password``.
"""
from __future__ import annotations

import asyncio
import json
import secrets
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .auto import AutoSettingsError
from .files import KINDS, MAX_BYTES, FileError
from .room import RoomError, room_players
from .sender import SendError
from .service import NotConfigured, Service
from .setup import SetupError

STATIC = Path(__file__).parent / "static"


class PreviewRequest(BaseModel):
    kind: str = Field(pattern="^(manual|sphere|unblock)$")
    location_id: int | None = None
    sphere: int | None = None


class ExecuteRequest(BaseModel):
    preview_id: str


class SettingsRequest(BaseModel):
    dry_run: bool


class RoomLookupRequest(BaseModel):
    room_url: str


def create_app(service: Service) -> FastAPI:
    app = FastAPI(title="Archipelago stand-in", docs_url=None, redoc_url=None, openapi_url=None)
    basic = HTTPBasic(auto_error=False)
    password = service.base_config.web_password

    @app.exception_handler(NotConfigured)
    async def not_configured(request: Request, exc: NotConfigured) -> JSONResponse:
        return JSONResponse({"detail": "Set up the slot first"}, status_code=503)

    boot = secrets.token_hex(8)  # changes when the process restarts

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "boot": boot}

    def auth(creds: HTTPBasicCredentials | None = Depends(basic)) -> None:
        if password is None:
            return
        if creds is None or not secrets.compare_digest(creds.password.encode(), password.encode()):
            raise HTTPException(401, "authentication required", headers={"WWW-Authenticate": 'Basic realm="standin"'})

    def guard(request: Request, _: None = Depends(auth)) -> None:
        if request.headers.get("x-standin") != "1":
            raise HTTPException(403, "missing X-Standin header")

    def error(e: SendError) -> HTTPException:
        return HTTPException(409, str(e))

    @app.get("/", dependencies=[Depends(auth)])
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/status", dependencies=[Depends(auth)])
    async def status() -> dict[str, Any]:
        return service.status()

    @app.get("/api/locations", dependencies=[Depends(auth)])
    async def locations() -> dict[str, Any]:
        return {"rows": service.tracker.rows(), "version": service.changes.version}

    @app.get("/api/players", dependencies=[Depends(auth)])
    async def players() -> list[dict[str, Any]]:
        return service.players()

    @app.get("/api/unblock/{player}", dependencies=[Depends(auth)])
    async def unblock(player: int, limit: int = 10) -> list[dict[str, Any]]:
        if player not in service.client.state.players:
            raise HTTPException(404, "no such player")
        rows = {r["location_id"]: r for r in service.tracker.rows()}
        return [{"target": rows[o.target], "sphere": o.sphere, "sends": len(o.plan),
                 "plan": [rows[loc] for loc in o.plan]}
                for o in await service.tracker.unblock(player, limit=min(max(limit, 1), 50))]

    @app.get("/api/log", dependencies=[Depends(auth)])
    async def send_log(limit: int = 200, source: str | None = None) -> list[dict[str, Any]]:
        return service.store.recent_sends(limit=min(max(limit, 1), 2000), source=source)

    @app.post("/api/preview", dependencies=[Depends(guard)])
    async def preview(req: PreviewRequest) -> dict[str, Any]:
        try:
            if req.kind == "manual":
                if req.location_id is None:
                    raise SendError("location_id is required")
                p = service.sender.preview_single(req.location_id)
            elif req.kind == "sphere":
                if req.sphere is None:
                    raise SendError("sphere is required")
                p = service.sender.preview_sphere(req.sphere)
            else:
                if req.location_id is None:
                    raise SendError("location_id is required")
                p = await service.sender.preview_target(req.location_id)
        except SendError as e:
            raise error(e) from e
        return p.as_dict()

    @app.post("/api/execute", dependencies=[Depends(guard)])
    async def execute(req: ExecuteRequest) -> dict[str, Any]:
        try:
            result = await service.sender.execute(req.preview_id)
        except SendError as e:
            raise error(e) from e
        return result.as_dict()

    @app.post("/api/settings", dependencies=[Depends(guard)])
    async def settings(req: SettingsRequest) -> dict[str, Any]:
        service.sender.set_dry_run(req.dry_run)
        await service.changes.bump()
        return {"dry_run": service.sender.dry_run}

    @app.get("/api/auto", dependencies=[Depends(auth)])
    async def auto_status() -> dict[str, Any]:
        return service.auto.status()

    @app.post("/api/auto", dependencies=[Depends(guard)])
    async def auto_update(changes: dict[str, Any]) -> dict[str, Any]:
        try:
            service.auto.update(changes)
        except AutoSettingsError as e:
            raise HTTPException(400, str(e)) from e
        await service.changes.bump()
        return service.auto.status()

    # ------------------------------------------------------------------ setup & files

    @app.get("/api/setup", dependencies=[Depends(auth)])
    async def setup_view() -> dict[str, Any]:
        return await asyncio.to_thread(service.setup_view)

    @app.post("/api/setup", dependencies=[Depends(guard)])
    async def setup_update(changes: dict[str, Any]) -> dict[str, Any]:
        try:
            await service.apply_setup(changes)
        except SetupError as e:
            raise HTTPException(400, str(e)) from e
        return await asyncio.to_thread(service.setup_view)

    @app.post("/api/setup/room", dependencies=[Depends(guard)])
    async def room_lookup(req: RoomLookupRequest) -> dict[str, Any]:
        try:
            return await room_players(req.room_url.strip())
        except RoomError as e:
            raise HTTPException(400, str(e)) from e

    @app.post("/api/files/{kind}", dependencies=[Depends(guard)])
    async def upload(kind: str, name: str, request: Request) -> dict[str, Any]:
        if kind not in KINDS:
            raise HTTPException(404, "unknown file kind")
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > MAX_BYTES[kind]:
                raise HTTPException(413, f"file is too large (limit {MAX_BYTES[kind] // (1024 * 1024)} MB)")
        replacing_in_use = service.setup.uses(kind, name)
        try:
            stored = await asyncio.to_thread(service.files.save, kind, name, bytes(data))
        except FileError as e:
            raise HTTPException(400, str(e)) from e
        if replacing_in_use:
            await service.file_replaced(kind, name)
        await service.changes.bump()
        return stored.as_dict()

    @app.delete("/api/files/{kind}/{name}", dependencies=[Depends(guard)])
    async def delete_file(kind: str, name: str) -> dict[str, Any]:
        if kind not in KINDS:
            raise HTTPException(404, "unknown file kind")
        if service.setup.uses(kind, name):
            raise HTTPException(409, f"{name} is used by the current setup; choose another file first")
        try:
            service.files.delete(kind, name)
        except FileError as e:
            raise HTTPException(404, str(e)) from e
        return {"deleted": name}

    @app.post("/api/restart", dependencies=[Depends(guard)])
    async def restart() -> dict[str, Any]:
        service.request_restart()
        return {"restarting": True}

    @app.get("/api/events", dependencies=[Depends(auth)])
    async def events(request: Request) -> StreamingResponse:
        async def stream():  # type: ignore[no-untyped-def]
            version = -1
            while not await request.is_disconnected() and not service.restart_requested.is_set():
                new = await service.changes.wait_newer(version, timeout=15)
                if new != version:
                    version = new
                    yield f"event: change\ndata: {json.dumps({'version': version})}\n\n"
                else:
                    yield ": keepalive\n\n"
                await asyncio.sleep(0.2)  # coalesce bursts (e.g. a whole sphere being sent)
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
