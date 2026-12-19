"""Keeps a logic evaluation of the stand-in slot up to date with the live connection.

The world is rebuilt once per seed (when the first sync arrives, since that brings
slot_data and the server's location list); after that every change in received items
or checked locations triggers a re-evaluation. AP objects are not thread-safe, so all
logic work runs in one worker thread at a time.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from .client import StandinClient
from .logic import Evaluation, LogicBuildError, LogicWorld, build_logic, parse_spoiler_options, receivers_for
from .state import ItemFlags

log = logging.getLogger(__name__)


@dataclass
class UnblockOption:
    target: int
    sphere: int
    plan: list[int]  # locations to send in order, ending with target


class LogicTracker:
    def __init__(self, client: StandinClient):
        self.client = client
        self.config = client.config
        self.status = "waiting"          # waiting | building | ready | error
        self.error: str | None = None
        self.error_details: dict[str, Any] = {}
        self.world: LogicWorld | None = None
        self.evaluation: Evaluation | None = None
        # Location -> sphere when holding only the starting inventory (a "normal playthrough"
        # order); None if it needs items from other worlds. Computed once per build.
        self.early_sphere: dict[int, int | None] = {}
        # Location -> evaluation counter at which it was first seen in logic.
        self.first_in_logic: dict[int, int] = {}
        self.excluded: frozenset[int] = frozenset()
        self._evaluations = 0
        self._built_for: tuple[str | None, int | None] | None = None
        self._lock = asyncio.Lock()
        self._dirty = asyncio.Event()
        self._fresh = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        client.add_listener(self._on_event)

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="logic-tracker")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def rebuild(self, config: Any) -> None:
        """Use new logic inputs (player file, apworlds, spoiler, overrides): rebuild the world."""
        self.config = config
        self._built_for = None
        if self.client.synced.is_set():
            self._fresh.clear()
            self._dirty.set()

    async def _on_event(self, event: str, data: dict[str, Any]) -> None:
        if event in ("synced", "items", "checked") and self.client.synced.is_set():
            self._fresh.clear()
            self._dirty.set()

    async def _loop(self) -> None:
        while True:
            await self._dirty.wait()
            self._dirty.clear()
            try:
                await self._update()
            except Exception as e:  # keep the loop alive; surface the error
                log.exception("logic update failed")
                self.status, self.error = "error", f"{type(e).__name__}: {e}"
            if not self._dirty.is_set():
                self._fresh.set()

    async def refresh(self, timeout: float = 120) -> Evaluation | None:
        """Wait until the evaluation reflects the client's current state."""
        if self.client.synced.is_set():
            self._fresh.clear()
            self._dirty.set()
        await asyncio.wait_for(self._fresh.wait(), timeout)
        return self.evaluation

    # ------------------------------------------------------------------ work

    async def _update(self) -> None:
        st = self.client.state
        key = (st.seed_name, st.slot)
        async with self._lock:
            if self._built_for != key:
                self.status, self.error, self.error_details = "building", None, {}
                self.world, self.evaluation = None, None
                self.early_sphere, self.first_in_logic, self.excluded = {}, {}, frozenset()
                try:
                    self.world = await asyncio.to_thread(self._build)
                except LogicBuildError as e:
                    self.status, self.error, self.error_details = "error", str(e), e.details
                    self._built_for = key  # don't retry the same failing build on every item
                    log.error("logic unavailable: %s", e)
                    return
                self._built_for = key
            if self.world is None:
                return
            received = list(st.received)
            missing = set(st.missing)
            scouts = dict(st.scouts)
            receivers = receivers_for(st.slot, st.players) if st.slot is not None else frozenset()
            if not self.early_sphere:
                start_items = [i for i in received if i.location < 0 and i.player == 0]
                early = await asyncio.to_thread(
                    self.world.evaluate, received=start_items, missing=missing, scouts=scouts, receivers=receivers)
                self.early_sphere = {loc: early.sphere.get(loc) for loc in missing}
                self.excluded = self.world.excluded_locations()
            evaluation = await asyncio.to_thread(
                self.world.evaluate, received=received, missing=missing, scouts=scouts, receivers=receivers)
            self._evaluations += 1
            for loc in evaluation.in_logic:
                self.first_in_logic.setdefault(loc, self._evaluations)
            self.evaluation = evaluation
            self.status = "ready"

    def _build(self) -> LogicWorld:
        st = self.client.state
        cfg = self.config
        assert cfg.game is not None
        overrides: dict[str, Any] = {}
        if cfg.spoiler is not None:
            overrides.update(parse_spoiler_options(cfg.spoiler.read_text(encoding="utf-8-sig"), cfg.slot, cfg.game))
        overrides.update(cfg.option_overrides)
        return build_logic(game=cfg.game, slot_name=cfg.slot, slot_data=st.slot_data,
                           server_locations=st.all_locations, player_yaml=cfg.player_yaml,
                           option_overrides=overrides, apworlds=cfg.apworlds)

    # ------------------------------------------------------------------ queries

    def rows(self) -> list[dict[str, Any]]:
        """Every missing location with item info plus logic status and sphere."""
        ev = self.evaluation
        rows = self.client.state.describe_missing()
        for row in rows:
            loc = row["location_id"]
            sphere = ev.sphere.get(loc) if ev else None
            row["sphere"] = sphere
            row["in_logic"] = sphere == 0
            row["logic"] = ("unknown" if ev is None else "in_logic" if sphere == 0
                            else "later" if sphere is not None else "blocked")
            row["excluded"] = loc in self.excluded
        return rows

    def plan_sphere(self, n: int) -> list[int]:
        """'Send sphere n': every location in spheres 0..n, in order."""
        if self.evaluation is None:
            return []
        return self.evaluation.up_to_sphere(n)

    async def plan_target(self, target: int) -> list[int]:
        if self.world is None or self.evaluation is None:
            return []
        st = self.client.state
        async with self._lock:
            return await asyncio.to_thread(self.world.plan_for_target, target, self.evaluation,
                                           received=list(st.received), scouts=dict(st.scouts))

    async def unblock(self, player: int, limit: int = 10) -> list[UnblockOption]:
        """Reachable locations holding progression for ``player``, cheapest first."""
        ev = self.evaluation
        if self.world is None or ev is None:
            return []
        st = self.client.state
        theirs = receivers_for(player, st.players)
        targets = sorted((loc for loc, s in st.scouts.items()
                          if s.player in theirs and s.flags & ItemFlags.PROGRESSION and loc in ev.sphere),
                         key=lambda loc: (ev.sphere[loc], loc))
        options: list[UnblockOption] = []
        for loc in targets[: max(limit * 3, limit)]:
            options.append(UnblockOption(loc, ev.sphere[loc], await self.plan_target(loc)))
        options.sort(key=lambda o: (len(o.plan), o.sphere, o.target))
        return options[:limit]
