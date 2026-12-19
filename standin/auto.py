"""Auto mode: behave like a slow, steady player.

Every ``interval`` (± jitter) it sends one location that is in logic *now* (sphere 0),
chosen by a strategy, subject to hourly/daily caps. It never sends when:

* not connected / not synced, or logic is not ready;
* logic is approximate (unless ``allow_approximate``);
* a cap is reached.

Settings and the on/off state are persisted, so a restart resumes where it was (it waits
one fresh interval first rather than catching up). Sends go through ``Sender`` and are
logged with source ``auto``; dry run applies as everywhere else.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from typing import Any

from .client import StandinClient
from .sender import Sender, SendError
from .state import ItemFlags
from .store import Store
from .tracker import LogicTracker

log = logging.getLogger(__name__)

STRATEGIES = ("lowest_sphere", "progression_first", "random")
EXCLUDED_MODES = ("prefer_others", "never", "allow")
SETTINGS_KEY = "auto"
CAPPED_STATUSES = ("sent", "dry_run", "unconfirmed")   # send log statuses that count toward caps


class AutoSettingsError(ValueError):
    pass


@dataclass
class AutoSettings:
    enabled: bool = False
    interval_minutes: float = 30.0
    jitter_percent: float = 30.0          # each wait is interval × (1 ± jitter)
    strategy: str = "lowest_sphere"
    max_per_hour: int = 3                 # 0 = no cap
    max_per_day: int = 30                 # 0 = no cap
    excluded: str = "prefer_others"       # how to treat locations the world marks excluded
    allow_approximate: bool = False       # send even when logic is only approximate

    def validated(self) -> AutoSettings:
        if not 0.05 <= self.interval_minutes <= 7 * 24 * 60:
            raise AutoSettingsError("interval must be between 0.05 minutes and 7 days")
        if not 0 <= self.jitter_percent <= 90:
            raise AutoSettingsError("jitter must be between 0 and 90 percent")
        if self.strategy not in STRATEGIES:
            raise AutoSettingsError(f"strategy must be one of {', '.join(STRATEGIES)}")
        if self.excluded not in EXCLUDED_MODES:
            raise AutoSettingsError(f"excluded must be one of {', '.join(EXCLUDED_MODES)}")
        if self.max_per_hour < 0 or self.max_per_day < 0:
            raise AutoSettingsError("caps cannot be negative (use 0 for no cap)")
        return self

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AutoSettings:
        known = {f.name: f for f in fields(cls)}
        unknown = set(data) - set(known)
        if unknown:
            raise AutoSettingsError(f"unknown setting(s): {', '.join(sorted(unknown))}")
        values: dict[str, Any] = {}
        for name, value in data.items():
            ftype = str(known[name].type)
            try:
                if ftype == "bool":
                    if not isinstance(value, bool):
                        raise TypeError
                    values[name] = value
                elif ftype == "int":
                    if isinstance(value, bool) or int(value) != value:
                        raise TypeError
                    values[name] = int(value)
                elif ftype == "float":
                    if isinstance(value, bool):
                        raise TypeError
                    values[name] = float(value)
                else:
                    values[name] = str(value)
            except (TypeError, ValueError):
                raise AutoSettingsError(f"{name}: invalid value {value!r}") from None
        return cls(**values)


class AutoMode:
    def __init__(self, client: StandinClient, tracker: LogicTracker, sender: Sender, store: Store, *,
                 clock: Callable[[], float] = time.time, rng: random.Random | None = None):
        self.client = client
        self.tracker = tracker
        self.sender = sender
        self.store = store
        self.clock = clock
        self.rng = rng or random.Random()
        self.next_at: float | None = None
        self.resumes_at: float | None = None     # when a reached cap frees up again
        self.waiting: str = "Paused"
        self.last: dict[str, Any] | None = None
        self.failures = 0
        self._dry_logged: set[int] = set()   # dry-run "sends" this session, so we don't repeat them
        self._task: asyncio.Task[None] | None = None
        self._on_change: list[Callable[[], Any]] = []
        self.settings = self._load()

    # ------------------------------------------------------------------ settings

    def _load(self) -> AutoSettings:
        raw = self.store.get_setting(SETTINGS_KEY)
        if not raw:
            return AutoSettings()
        try:
            return AutoSettings.from_dict(raw).validated()
        except AutoSettingsError as e:
            log.error("stored auto settings are invalid (%s); using defaults, paused", e)
            return AutoSettings()

    def update(self, changes: dict[str, Any]) -> AutoSettings:
        merged = AutoSettings.from_dict({**asdict(self.settings), **changes}).validated()
        timing_changed = (merged.interval_minutes, merged.jitter_percent) != \
            (self.settings.interval_minutes, self.settings.jitter_percent)
        turned_on = merged.enabled and not self.settings.enabled
        self.settings = merged
        self.store.set_setting(SETTINGS_KEY, asdict(merged))
        if not merged.enabled:
            self.next_at = None
            self.waiting = "Paused"
        elif turned_on or timing_changed:
            self.failures = 0
            self.next_at = self.clock() + self._delay()
        log.info("auto mode settings: %s", asdict(merged))
        self._changed()
        return merged

    def add_change_listener(self, fn: Callable[[], Any]) -> None:
        self._on_change.append(fn)

    def _changed(self) -> None:
        for fn in self._on_change:
            res = fn()
            if asyncio.iscoroutine(res):
                asyncio.ensure_future(res)

    # ------------------------------------------------------------------ loop

    def start(self, poll_seconds: float = 2.0) -> None:
        if self._task is None:
            if self.settings.enabled and self.next_at is None:
                self.next_at = self.clock() + self._delay()  # resume: wait a fresh interval
            self._task = asyncio.create_task(self._loop(poll_seconds), name="auto-mode")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self, poll_seconds: float) -> None:
        while True:
            before = (self.waiting, self.next_at, id(self.last))
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("auto mode tick failed")
            if (self.waiting, self.next_at, id(self.last)) != before:
                self._changed()
            await asyncio.sleep(poll_seconds)

    def _delay(self) -> float:
        s = self.settings
        j = s.jitter_percent / 100
        return s.interval_minutes * 60 * self.rng.uniform(1 - j, 1 + j)

    async def tick(self) -> int | None:
        """Send one location if one is due and allowed. Returns the location sent, if any."""
        s = self.settings
        now = self.clock()
        if not s.enabled:
            self.waiting, self.next_at = "Paused", None
            return None
        if self.next_at is None:
            self.next_at = now + self._delay()
        cap = self._cap(now)
        self.resumes_at = cap[1] if cap else None
        if cap:
            self.waiting = cap[0]
            return None
        if now < self.next_at:
            self.waiting = "Waiting for the next send"
            return None
        blocked = self._blocked_reason(now)
        if blocked:
            self.waiting = blocked
            return None
        await self.tracker.refresh()
        loc = self.choose()
        if loc is None:
            self.waiting = "Nothing in logic to send; waiting for items"
            return None
        try:
            result = await self.sender.send([loc], source="auto")
        except SendError as e:
            self.failures += 1
            self.last = {"at": now, "location_id": loc, "status": "failed", "error": str(e)}
            if self.failures >= 3:
                self.update({"enabled": False})
                self.waiting = f"Paused after 3 failed sends: {e}"
            else:
                self.next_at = now + 60
                self.waiting = f"Send failed ({e}); retrying in a minute"
            return None
        self.failures = 0
        if result.dry_run:
            self._dry_logged.add(loc)
        st = self.client.state
        self.last = {"at": now, "location_id": loc, "location": st.location_name(loc), "status": result.status}
        self.next_at = now + self._delay()
        self.waiting = "Waiting for the next send"
        return loc

    def _blocked_reason(self, now: float) -> str | None:
        s = self.settings
        if not self.client.synced.is_set():
            return "Waiting for the server connection"
        if self.tracker.status != "ready" or self.tracker.world is None:
            return f"Waiting for logic ({self.tracker.error or self.tracker.status})"
        if not self.tracker.world.report.exact and not s.allow_approximate:
            return "Logic is approximate; auto mode is held (allow approximate logic to override)"
        return None

    def _cap(self, now: float) -> tuple[str, float] | None:
        """(reason, time the window frees a slot) if an hourly/daily cap is reached."""
        s = self.settings
        for limit, window, reason in ((s.max_per_day, 86400, "Daily cap reached"),
                                      (s.max_per_hour, 3600, "Hourly cap reached")):
            if limit and self._count_since(now - window) >= limit:
                oldest_counted = self.store.nth_newest_send_ts(limit, now - window, source="auto",
                                                               statuses=CAPPED_STATUSES)
                return reason, (oldest_counted or now) + window
        return None

    def _count_since(self, since: float) -> int:
        """Auto sends in the window. Dry-run ones count too, so dry runs behave like the real
        thing, and so do unconfirmed ones, which may have reached the server."""
        return self.store.count_sends_since(since, source="auto", statuses=CAPPED_STATUSES)

    # ------------------------------------------------------------------ choosing

    def candidates(self) -> list[int]:
        ev = self.tracker.evaluation
        if ev is None:
            return []
        missing = self.client.state.missing
        # Dry-run "sends" leave locations missing; don't pick them again until dry run is off.
        skip = self._dry_logged if self.sender.dry_run else set()
        pool = sorted(loc for loc in ev.in_logic if loc in missing and loc not in skip)
        excluded = self.tracker.excluded
        mode = self.settings.excluded
        if mode == "never":
            pool = [loc for loc in pool if loc not in excluded]
        elif mode == "prefer_others":
            preferred = [loc for loc in pool if loc not in excluded]
            pool = preferred or pool
        return pool

    def choose(self) -> int | None:
        pool = self.candidates()
        if not pool:
            return None
        strategy = self.settings.strategy
        if strategy == "random":
            return self.rng.choice(pool)
        if strategy == "progression_first":
            scouts = self.client.state.scouts
            ev = self.tracker.evaluation
            ours = ev.receivers if ev else frozenset()
            for_others = [loc for loc in pool if loc in scouts and scouts[loc].flags & ItemFlags.PROGRESSION
                          and scouts[loc].player not in ours]
            pool = for_others or pool
        return self._earliest(pool)

    def _earliest(self, pool: list[int]) -> int:
        """Lowest 'playthrough' sphere first, then whatever has been in logic longest; ties random."""
        early = self.tracker.early_sphere
        first = self.tracker.first_in_logic

        def key(loc: int) -> tuple[float, float]:
            e = early.get(loc)
            return (e if e is not None else float("inf"), first.get(loc, float("inf")))

        best = min(key(loc) for loc in pool)
        return self.rng.choice([loc for loc in pool if key(loc) == best])

    # ------------------------------------------------------------------ view

    def status(self) -> dict[str, Any]:
        now = self.clock()
        s = self.settings
        return {
            "settings": asdict(s),
            "next_at": self.next_at,
            "resumes_at": self.resumes_at,
            "seconds_to_next": max(0.0, self.next_at - now) if self.next_at else None,
            "waiting": self.waiting,
            "last": self.last,
            "sent_last_hour": self._count_since(now - 3600),
            "sent_last_day": self._count_since(now - 86400),
            "candidates": len(self.candidates()),
        }
