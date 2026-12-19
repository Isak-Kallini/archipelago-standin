"""Every location that leaves this service goes through ``Sender``.

* Sends are previewed first; a preview is a fixed, ordered list of location ids that can
  be executed once (manual, sphere and unblock flows). Auto mode calls ``send`` directly.
* Global dry run: the send is logged as ``dry_run`` and nothing goes to the server.
* Everything is written to the log *before* it is sent (status ``pending``) and updated
  afterwards: ``sent``; ``failed`` (nothing went out); or ``unconfirmed`` (it went out but
  the server did not confirm it, so it may have been applied). A row stays ``pending`` only
  if the process died mid-send.
* The client below enforces the hard limits (own missing locations only, no goal).
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .client import StandinClient, Unconfirmed
from .state import classification_label
from .store import Store
from .tracker import LogicTracker

log = logging.getLogger(__name__)

PREVIEW_TTL = 600.0
SOURCES = ("manual", "sphere", "unblock", "auto")


class SendError(RuntimeError):
    pass


@dataclass
class Preview:
    id: str
    kind: str                 # manual | sphere | unblock
    locations: list[int]
    rows: list[dict[str, Any]]
    warnings: list[str]
    dry_run: bool
    created: float = field(default_factory=time.monotonic)

    def summary(self) -> dict[str, Any]:
        by_receiver = Counter(r["receiver"] for r in self.rows)
        return {
            "count": len(self.rows),
            "progression": sum(1 for r in self.rows if r["classification"] == "progression"),
            "by_receiver": dict(by_receiver.most_common()),
        }

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "rows": self.rows, "warnings": self.warnings,
                "dry_run": self.dry_run, "summary": self.summary()}


@dataclass
class SendResult:
    batch: str
    locations: list[int]
    dry_run: bool
    status: str               # sent | dry_run | failed | unconfirmed
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"batch": self.batch, "count": len(self.locations), "locations": self.locations,
                "dry_run": self.dry_run, "status": self.status, "error": self.error}


class Sender:
    def __init__(self, client: StandinClient, tracker: LogicTracker, store: Store, *, default_dry_run: bool = True,
                 clock: Callable[[], float] = time.time):
        self.client = client
        self.clock = clock
        self.tracker = tracker
        self.store = store
        self._default_dry_run = default_dry_run
        self._previews: dict[str, Preview] = {}
        self._lock = asyncio.Lock()
        self._listeners: list[Callable[[SendResult, str], Awaitable[None] | None]] = []

    # ------------------------------------------------------------------ settings

    @property
    def dry_run(self) -> bool:
        return bool(self.store.get_setting("dry_run", self._default_dry_run))

    def set_dry_run(self, value: bool) -> None:
        self.store.set_setting("dry_run", bool(value))
        log.warning("dry run %s", "enabled" if value else "DISABLED: sends go to the server")

    def add_listener(self, fn: Callable[[SendResult, str], Awaitable[None] | None]) -> None:
        self._listeners.append(fn)

    # ------------------------------------------------------------------ previews

    def _rows_for(self, locations: list[int]) -> list[dict[str, Any]]:
        by_id = {r["location_id"]: r for r in self.tracker.rows()}
        return [by_id[loc] for loc in locations]

    def _new_preview(self, kind: str, locations: list[int], warnings: list[str]) -> Preview:
        self._expire()
        if not locations:
            raise SendError("nothing to send")
        if not self.client.synced.is_set():
            raise SendError("not connected to the server")
        unknown = [loc for loc in locations if loc not in self.client.state.missing]
        if unknown:
            raise SendError(f"not missing locations of this slot: {unknown}")
        rows = self._rows_for(locations)
        warnings = list(warnings)
        world = self.tracker.world
        if self.tracker.status != "ready":
            warnings.append(f"logic is unavailable ({self.tracker.error or self.tracker.status}); "
                            "in-logic status is unknown")
        elif world is not None and not world.report.exact:
            warnings.append("logic for this world is approximate")
        if self.dry_run:
            warnings.append("dry run is on: this will only be logged, nothing is sent")
        p = Preview(id=secrets.token_urlsafe(12), kind=kind, locations=list(locations), rows=rows,
                    warnings=warnings, dry_run=self.dry_run)
        self._previews[p.id] = p
        return p

    def _expire(self) -> None:
        cutoff = time.monotonic() - PREVIEW_TTL
        for pid in [pid for pid, p in self._previews.items() if p.created < cutoff]:
            del self._previews[pid]

    def preview_single(self, location: int) -> Preview:
        ev = self.tracker.evaluation
        warnings = []
        if ev is not None and location in self.client.state.missing and location not in ev.in_logic:
            sphere = ev.sphere.get(location)
            warnings.append("this location is not in logic yet" +
                            (f" (sphere {sphere})" if sphere is not None else " (blocked by other players' items)"))
        return self._new_preview("manual", [location], warnings)

    def preview_sphere(self, n: int) -> Preview:
        if self.tracker.evaluation is None:
            raise SendError("logic is unavailable, so spheres are unknown")
        if n < 0:
            raise SendError("sphere must be 0 or higher")
        return self._new_preview("sphere", self.tracker.plan_sphere(n), [])

    async def preview_target(self, target: int) -> Preview:
        if self.tracker.evaluation is None:
            raise SendError("logic is unavailable")
        plan = await self.tracker.plan_target(target)
        if not plan:
            raise SendError("that location cannot be reached with the items this slot can get")
        return self._new_preview("unblock", plan, [])

    def get_preview(self, preview_id: str) -> Preview | None:
        self._expire()
        return self._previews.get(preview_id)

    async def execute(self, preview_id: str) -> SendResult:
        self._expire()
        preview = self._previews.pop(preview_id, None)
        if preview is None:
            raise SendError("this preview has expired or was already used; preview again")
        if preview.dry_run != self.dry_run:
            raise SendError("dry run was switched since this preview; preview again")
        stale = [loc for loc in preview.locations if loc not in self.client.state.missing]
        if stale:
            raise SendError(f"{len(stale)} location(s) were checked since the preview; preview again")
        return await self.send(preview.locations, source=preview.kind)

    # ------------------------------------------------------------------ sending

    async def send(self, locations: list[int], *, source: str) -> SendResult:
        if source not in SOURCES:
            raise ValueError(f"unknown source {source!r}")
        async with self._lock:
            st = self.client.state
            dry = self.dry_run
            batch = secrets.token_hex(6)
            ev = self.tracker.evaluation
            ts = self.clock()
            rows = []
            for loc in locations:
                scout = st.scouts.get(loc)
                rows.append({
                    "ts": ts, "batch": batch, "seed": st.seed_name, "slot": self.client.config.slot,
                    "location_id": loc, "location": st.location_name(loc),
                    "item": st.item_name(scout.player, scout.item) if scout else None,
                    "receiver": st.player_name(scout.player) if scout else None,
                    "receiver_slot": scout.player if scout else None,
                    "classification": classification_label(scout.flags) if scout else None,
                    "sphere": ev.sphere.get(loc) if ev else None,
                    "source": source, "dry_run": int(dry), "status": "dry_run" if dry else "pending",
                })
            ids = self.store.log_sends(rows)
            if dry:
                result = SendResult(batch, list(locations), True, "dry_run")
            else:
                try:
                    await self.client.send_checks(locations)
                except Unconfirmed as e:
                    # Sent, but not confirmed: it may have been applied. Don't call it failed.
                    msg = f"sent, but not confirmed: {e}"
                    self.store.update_status(ids, "unconfirmed", msg)
                    result = SendResult(batch, list(locations), False, "unconfirmed", msg)
                except Exception as e:  # noqa: BLE001 - nothing went out; the log must not stay pending
                    msg = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                    self.store.update_status(ids, "failed", msg)
                    result = SendResult(batch, list(locations), False, "failed", msg)
                else:
                    self.store.update_status(ids, "sent")
                    result = SendResult(batch, list(locations), False, "sent")
            log.info("%s %d location(s) [%s]: %s", result.status, len(locations), source,
                     ", ".join(r["location"] for r in rows[:5]) + (" ..." if len(rows) > 5 else ""))
        for fn in list(self._listeners):
            try:
                res = fn(result, source)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                log.exception("send listener failed")
        if result.status in ("failed", "unconfirmed"):
            raise SendError(result.error or "send failed")
        return result
