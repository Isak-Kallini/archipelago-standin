"""Wires the long-running pieces together: client, logic tracker, sender, store, web UI.

Runs headless: the connection, logic and auto mode keep going whether or not anyone has
the page open. The web UI observes, requests previews/sends, and edits the slot setup.

The slot-specific pieces (client, tracker, sender, auto mode) form a *session* that is
replaced when the setup changes. The store, uploaded files and change feed live as long
as the process.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any

from . import apenv
from .auto import AutoMode
from .client import StandinClient
from .config import Config
from .files import FileStore
from .logic import LogicBuildError, apworld_load, installed_games, load_worlds
from .sender import Sender
from .setup import Setup, SetupError, SetupManager
from .store import Store
from .tracker import LogicTracker

log = logging.getLogger(__name__)

CONNECTION_FIELDS = ("room_url", "server", "slot", "game", "password")


class NotConfigured(RuntimeError):
    pass


class Changes:
    """A version counter the UI can long-poll / stream: bumps on anything visible."""

    def __init__(self) -> None:
        self.version = 0
        self._cond = asyncio.Condition()

    async def bump(self, *_: Any) -> None:
        async with self._cond:
            self.version += 1
            self._cond.notify_all()

    async def wait_newer(self, version: int, timeout: float) -> int:
        async with self._cond:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._cond.wait_for(lambda: self.version > version), timeout)
            return self.version


@dataclass
class Session:
    config: Config
    client: StandinClient
    tracker: LogicTracker
    sender: Sender
    auto: AutoMode
    tasks: list[asyncio.Task[Any]] = field(default_factory=list)


class Service:
    def __init__(self, config: Config, *, client_kwargs: dict[str, Any] | None = None):
        self.base_config = config
        self._client_kwargs = dict(client_kwargs or {})
        apenv.init(config.ap_path, user_dir=config.data_dir / "archipelago")
        config.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(config.data_dir / "standin.sqlite3")
        self.files = FileStore(config.data_dir)
        self.setup = SetupManager(self.store, self.files, config)
        self.changes = Changes()
        self.session: Session | None = None
        self.setup_error: str | None = None
        self.restart_requested = asyncio.Event()
        self._lock = asyncio.Lock()
        self._tasks: list[asyncio.Task[Any]] = []

    # ------------------------------------------------------------------ session access

    def _need(self) -> Session:
        if self.session is None:
            raise NotConfigured("the slot is not set up yet")
        return self.session

    @property
    def config(self) -> Config:
        return self.session.config if self.session else self.base_config

    @property
    def client(self) -> StandinClient:
        return self._need().client

    @property
    def tracker(self) -> LogicTracker:
        return self._need().tracker

    @property
    def sender(self) -> Sender:
        return self._need().sender

    @property
    def auto(self) -> AutoMode:
        return self._need().auto

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self._tasks = [asyncio.create_task(self._watch_tracker(), name="tracker-watch")]
        async with self._lock:
            await self._start_session()

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_session()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self.store.close()

    async def _start_session(self) -> None:
        self.setup_error = None
        try:
            cfg = self.setup.config()
        except SetupError as e:
            self.setup_error = str(e)
            return
        # Load apworlds up front so the setup page can show what each provides.
        try:
            await asyncio.to_thread(load_worlds, cfg.apworlds)
        except LogicBuildError as e:
            self.setup_error = str(e)
        if cfg.connection_problems():
            return
        client = StandinClient(cfg, **self._client_kwargs)
        tracker = LogicTracker(client)
        sender = Sender(client, tracker, self.store, default_dry_run=cfg.dry_run)
        auto = AutoMode(client, tracker, sender, self.store)
        auto.add_change_listener(self.changes.bump)
        client.add_listener(self._on_client_event)
        sender.add_listener(self.changes.bump)
        session = Session(cfg, client, tracker, sender, auto)
        tracker.start()
        auto.start()
        session.tasks = [asyncio.create_task(client.run(), name="client")]
        self.session = session
        log.info("standing in for %s (%s) via %s", cfg.slot, cfg.game, cfg.room_url or cfg.server)
        await self.changes.bump()

    async def _stop_session(self) -> None:
        session, self.session = self.session, None
        if session is None:
            return
        await session.auto.stop()
        await session.client.stop()
        await session.tracker.stop()
        for t in session.tasks:
            t.cancel()
        await asyncio.gather(*session.tasks, return_exceptions=True)
        await self.changes.bump()

    async def apply_setup(self, changes: dict[str, Any]) -> None:
        """Save setup changes and act on them: reconnect, or only rebuild logic."""
        async with self._lock:
            old, new = self.setup.update(changes)
            if old == new:
                return
            if old.target() != new.target():
                # Acting for a different slot or room: never carry live sending over.
                self.store.set_setting("dry_run", True)
                auto = dict(self.store.get_setting("auto") or {})
                if auto.get("enabled"):
                    auto["enabled"] = False
                    self.store.set_setting("auto", auto)
                if self.session is not None:
                    self.session.auto.update({"enabled": False})
            same_connection = all(getattr(old, f) == getattr(new, f) for f in CONNECTION_FIELDS)
            if self.session is not None and same_connection:
                try:
                    cfg = self.setup.config()
                    await asyncio.to_thread(load_worlds, cfg.apworlds)
                except (SetupError, LogicBuildError) as e:
                    self.setup_error = str(e)
                    raise SetupError(str(e)) from None
                self.setup_error = None
                self.session.config = cfg
                self.session.client.config = cfg
                self.session.tracker.rebuild(cfg)
                await self.changes.bump()
                return
            await self._stop_session()
            await self._start_session()

    async def file_replaced(self, kind: str, name: str) -> None:
        """A file the setup uses was uploaded again: pick up the new contents."""
        async with self._lock:
            if kind == "worlds":
                with contextlib.suppress(LogicBuildError):
                    await asyncio.to_thread(load_worlds, [self.files.path(kind, name)])
            if self.session is not None:
                self.session.tracker.rebuild(self.session.config)

    def request_restart(self) -> None:
        self.restart_requested.set()

    async def _on_client_event(self, event: str, data: dict[str, Any]) -> None:
        await self.changes.bump()

    async def _watch_tracker(self) -> None:
        """Bump the change counter when a logic evaluation lands."""
        last = None
        while True:
            await asyncio.sleep(0.25)
            session = self.session
            current = (id(session), session.tracker.status, id(session.tracker.evaluation)) if session else None
            if current != last:
                last = current
                await self.changes.bump()

    # ------------------------------------------------------------------ views

    def status(self) -> dict[str, Any]:
        if self.session is None:
            return {"configured": False, "problems": self._problems(), "version": self.changes.version}
        st = self.client.state
        world = self.tracker.world
        ev = self.tracker.evaluation
        spheres: dict[str, int] = {}
        if ev is not None:
            for s in ev.sphere.values():
                spheres[str(s)] = spheres.get(str(s), 0) + 1
        return {
            "configured": True,
            "slot": self.config.slot,
            "game": self.config.game,
            "seed": st.seed_name,
            "server": self.client.address,
            "connected": self.client.connected.is_set(),
            "synced": self.client.synced.is_set(),
            "last_error": self.client.last_error,
            "server_version": ".".join(map(str, st.server_version)) if st.server_version else None,
            "generator_version": ".".join(map(str, st.generator_version)) if st.generator_version else None,
            "ap_version": ".".join(map(str, apenv.ap_version())),
            "dry_run": self.sender.dry_run,
            "counts": {"missing": len(st.missing), "checked": len(st.checked), "received": len(st.received)},
            "logic": {
                "status": self.tracker.status,
                "error": self.tracker.error,
                "error_details": {k: v for k, v in self.tracker.error_details.items() if k != "report"},
                "mode": world.report.mode if world else None,
                "exact": world.report.exact if world else None,
                "warnings": world.report.warnings if world else [],
                "spheres": spheres,
                "blocked": len(ev.unreachable) if ev else None,
            },
            "auto": {"enabled": self.auto.settings.enabled, "waiting": self.auto.waiting,
                     "next_at": self.auto.next_at},
            "version": self.changes.version,
        }

    def players(self) -> list[dict[str, Any]]:
        st = self.client.state
        return [{"slot": p.slot, "name": p.alias or p.name, "game": p.game, "is_group": p.type == 2,
                 "is_me": p.slot == st.slot}
                for p in sorted(st.players.values(), key=lambda p: p.slot)]

    # ------------------------------------------------------------------ setup view

    def _problems(self) -> list[str]:
        if self.setup_error:
            return [self.setup_error]
        try:
            return self.setup.config().connection_problems()
        except SetupError as e:
            return [str(e)]

    def setup_view(self) -> dict[str, Any]:
        s: Setup = self.setup.setup
        files: dict[str, list[dict[str, Any]]] = {}
        for kind in ("players", "worlds", "spoilers"):
            files[kind] = []
            for f in self.files.list(kind):
                d = f.as_dict()
                d["in_use"] = self.setup.uses(kind, f.name)
                if kind == "worlds":
                    load = apworld_load(self.files.root / kind / f.name)
                    d["load"] = None if load is None else {"status": load.status, "game": load.game,
                                                           "message": load.message}
                files[kind].append(d)
        try:
            games = installed_games()
        except Exception as e:  # noqa: BLE001 - shown, not fatal
            log.warning("could not list games: %s", e)
            games = []
        return {"setup": s.public(), "problems": self._problems(), "files": files, "games": games,
                "ap_version": ".".join(map(str, apenv.ap_version())),
                "configured": self.session is not None, "restart_pending": self.restart_requested.is_set()}
