"""Wires the long-running pieces together: client, logic tracker, sender, store, web UI.

Runs headless: the connection, logic and (later) auto mode keep going whether or not
anyone has the page open. The web UI only observes and requests previews/sends.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from .auto import AutoMode
from .client import StandinClient
from .config import Config
from .sender import Sender
from .store import Store
from .tracker import LogicTracker

log = logging.getLogger(__name__)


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


class Service:
    def __init__(self, config: Config, *, client: StandinClient | None = None):
        self.config = config
        self.client = client or StandinClient(config)
        self.tracker = LogicTracker(self.client)
        self.store = Store(config.data_dir / "standin.sqlite3")
        self.sender = Sender(self.client, self.tracker, self.store, default_dry_run=config.dry_run)
        self.changes = Changes()
        self.auto = AutoMode(self.client, self.tracker, self.sender, self.store)
        self.auto.add_change_listener(self.changes.bump)
        self.client.add_listener(self._on_client_event)
        self.sender.add_listener(self.changes.bump)
        self._tasks: list[asyncio.Task[Any]] = []

    async def _on_client_event(self, event: str, data: dict[str, Any]) -> None:
        await self.changes.bump()

    async def _watch_tracker(self) -> None:
        """Bump the change counter when a logic evaluation lands."""
        last = None
        while True:
            await asyncio.sleep(0.25)
            current = (self.tracker.status, id(self.tracker.evaluation))
            if current != last:
                last = current
                await self.changes.bump()

    async def start(self) -> None:
        self.tracker.start()
        self.auto.start()
        self._tasks = [asyncio.create_task(self.client.run(), name="client"),
                       asyncio.create_task(self._watch_tracker(), name="tracker-watch")]

    async def stop(self) -> None:
        await self.auto.stop()
        await self.client.stop()
        await self.tracker.stop()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self.store.close()

    # ------------------------------------------------------------------ views

    def status(self) -> dict[str, Any]:
        st = self.client.state
        world = self.tracker.world
        ev = self.tracker.evaluation
        spheres: dict[str, int] = {}
        if ev is not None:
            for s in ev.sphere.values():
                spheres[str(s)] = spheres.get(str(s), 0) + 1
        return {
            "slot": self.config.slot,
            "game": self.config.game,
            "seed": st.seed_name,
            "server": self.client.address,
            "connected": self.client.connected.is_set(),
            "synced": self.client.synced.is_set(),
            "last_error": self.client.last_error,
            "server_version": ".".join(map(str, st.server_version)) if st.server_version else None,
            "generator_version": ".".join(map(str, st.generator_version)) if st.generator_version else None,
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
