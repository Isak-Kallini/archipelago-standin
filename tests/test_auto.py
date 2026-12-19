"""Stage 4: auto mode."""
from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from standin.auto import AutoMode, AutoSettings, AutoSettingsError
from standin.client import StandinClient
from standin.sender import Sender, SendError
from standin.service import Service
from standin.state import ItemFlags
from standin.store import Store
from standin.tracker import LogicTracker
from standin.web import create_app

from .conftest import make_config
from .support import MultiServer


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@dataclass
class Rig:
    client: StandinClient
    tracker: LogicTracker
    sender: Sender
    store: Store
    auto: AutoMode
    clock: Clock

    def fresh_auto(self) -> AutoMode:
        return AutoMode(self.client, self.tracker, self.sender, self.store, clock=self.clock, rng=random.Random(1))


@pytest.fixture
async def rig(standin: StandinClient, tmp_path: Path) -> AsyncIterator[Rig]:
    tracker = LogicTracker(standin)
    tracker.start()
    await tracker.refresh()
    assert tracker.status == "ready"
    clock = Clock()
    store = Store(tmp_path / "auto.sqlite3")
    sender = Sender(standin, tracker, store, default_dry_run=True, clock=clock)
    auto = AutoMode(standin, tracker, sender, store, clock=clock, rng=random.Random(7))
    try:
        yield Rig(standin, tracker, sender, store, auto, clock)
    finally:
        await auto.stop()
        await tracker.stop()
        store.close()


def test_settings_validation() -> None:
    AutoSettings().validated()
    for bad in ({"strategy": "fastest"}, {"interval_minutes": 0}, {"jitter_percent": 95},
                {"max_per_hour": -1}, {"excluded": "maybe"}):
        with pytest.raises(AutoSettingsError):
            AutoSettings.from_dict(bad).validated()
    for bad in ({"enabled": "yes"}, {"max_per_day": 2.5}, {"nope": 1}):
        with pytest.raises(AutoSettingsError):
            AutoSettings.from_dict(bad)


async def test_timing_jitter_and_persistence(rig: Rig) -> None:
    auto = rig.auto
    assert await auto.tick() is None and auto.waiting == "Paused"
    auto.update({"enabled": True, "interval_minutes": 10, "jitter_percent": 20, "max_per_hour": 0, "max_per_day": 0})
    delay = auto.next_at - rig.clock()
    assert 480 <= delay <= 720
    assert await auto.tick() is None  # not due yet
    rig.clock.advance(delay)
    loc = await auto.tick()
    assert loc in rig.tracker.evaluation.in_logic
    log = rig.store.recent_sends()
    assert log[0]["location_id"] == loc and log[0]["source"] == "auto" and log[0]["status"] == "dry_run"
    assert 480 <= auto.next_at - rig.clock() <= 720
    # dry run: the same location is not picked twice
    rig.clock.advance(721)
    assert await auto.tick() not in (None, loc)

    again = rig.fresh_auto()   # settings survive a restart; a fresh interval is waited first
    assert again.settings.enabled and again.settings.interval_minutes == 10
    again.start(poll_seconds=3600)
    assert again.next_at is not None and again.next_at > rig.clock()
    await again.stop()


async def test_caps(rig: Rig) -> None:
    auto = rig.auto
    auto.update({"enabled": True, "interval_minutes": 1, "jitter_percent": 0, "max_per_hour": 2, "max_per_day": 3})
    sent = []
    first_at = rig.clock() + 61
    for _ in range(3):
        rig.clock.advance(61)
        sent.append(await auto.tick())
    assert sent[0] and sent[1] and sent[2] is None and auto.waiting == "Hourly cap reached"
    assert auto.resumes_at == first_at + 3600   # the first of the two sends leaves the window
    rig.clock.advance(1)
    assert await auto.tick() is None and auto.waiting == "Hourly cap reached"  # reported before it is due
    rig.clock.advance(3600)
    assert await auto.tick() is not None
    rig.clock.advance(3600)
    assert await auto.tick() is None and auto.waiting == "Daily cap reached"
    assert auto.status()["sent_last_day"] == 3
    rig.clock.advance(86400)
    assert await auto.tick() is not None


async def test_strategies(rig: Rig) -> None:
    auto, tracker, st = rig.auto, rig.tracker, rig.client.state
    pool = auto.candidates()
    assert len(pool) > 3

    auto.update({"strategy": "lowest_sphere"})
    early = tracker.early_sphere
    best = min(early[loc] for loc in pool if early[loc] is not None)
    assert early[auto.choose()] == best

    auto.update({"strategy": "progression_first"})
    me = st.slot
    for_others = {loc for loc in pool if st.scouts[loc].flags & ItemFlags.PROGRESSION and st.scouts[loc].player != me}
    if for_others:
        assert auto.choose() in for_others

    auto.update({"strategy": "random"})
    picks = {auto.choose() for _ in range(40)}
    assert len(picks) > 3 and picks <= set(pool)


async def test_excluded_handling(rig: Rig) -> None:
    auto, tracker = rig.auto, rig.tracker
    pool = auto.candidates()
    keep = pool[-1]
    tracker.excluded = frozenset(pool[:-1])
    auto.update({"excluded": "prefer_others"})
    assert auto.candidates() == [keep]
    auto.update({"excluded": "never"})
    assert auto.candidates() == [keep]
    tracker.excluded = frozenset(pool)
    assert auto.candidates() == []
    auto.update({"excluded": "prefer_others"})
    assert auto.candidates() == pool  # only excluded left: use them
    auto.update({"excluded": "allow"})
    assert auto.candidates() == pool


async def test_holds_when_logic_approximate_or_disconnected(rig: Rig) -> None:
    auto = rig.auto
    auto.update({"enabled": True, "interval_minutes": 1, "jitter_percent": 0})
    rig.clock.advance(61)
    rig.tracker.world.report.exact = False
    assert await auto.tick() is None and "approximate" in auto.waiting
    auto.update({"allow_approximate": True})
    rig.clock.advance(61)
    assert await auto.tick() is not None
    rig.tracker.world.report.exact = True

    rig.clock.advance(61)
    rig.client.synced.clear()
    assert await auto.tick() is None and "connection" in auto.waiting
    rig.client.synced.set()


async def test_pauses_after_repeated_failures(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    auto = rig.auto

    async def broken(locations, *, source):  # type: ignore[no-untyped-def]
        raise SendError("server said no")
    monkeypatch.setattr(rig.sender, "send", broken)
    auto.update({"enabled": True, "interval_minutes": 1, "jitter_percent": 0})
    for _ in range(3):
        rig.clock.advance(61)
        await auto.tick()
    assert not auto.settings.enabled and "3 failed sends" in auto.waiting


async def test_send_outcomes_are_logged_honestly(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing went out -> failed; went out but unconfirmed -> unconfirmed; never left pending."""
    rig.sender.set_dry_run(False)
    client = rig.client
    first, second = sorted(client.state.missing)[:2]

    async def socket_gone(msgs):  # type: ignore[no-untyped-def]
        raise ConnectionError("socket closed")
    monkeypatch.setattr(client, "_send", socket_gone)
    with pytest.raises(SendError, match="ConnectionError"):
        await rig.sender.send([first], source="manual")

    async def swallowed(msgs):  # type: ignore[no-untyped-def]
        pass  # "sent", but the server never hears of it, so it never confirms
    real_send_checks = client.send_checks
    monkeypatch.setattr(client, "_send", swallowed)
    monkeypatch.setattr(client, "send_checks", lambda locs: real_send_checks(locs, timeout=0.2))
    with pytest.raises(SendError, match="not confirmed"):
        await rig.sender.send([second], source="auto")

    statuses = {r["location_id"]: r["status"] for r in rig.store.recent_sends()}
    assert statuses == {first: "failed", second: "unconfirmed"}
    assert rig.auto._count_since(0) == 1  # unconfirmed auto sends count toward the caps


async def test_live_auto_sends_for_real(rig: Rig) -> None:
    """Real clock, real server: auto mode checks locations one at a time."""
    clock = rig.clock
    rig.sender.set_dry_run(False)
    auto = rig.auto
    auto.update({"enabled": True, "interval_minutes": 0.05, "jitter_percent": 0, "max_per_hour": 2,
                 "max_per_day": 0})
    auto.start(poll_seconds=0.05)
    checked_before = set(rig.client.state.checked)
    for _ in range(200):
        clock.advance(1)   # 3s interval in fake time, but the loop runs on real asyncio time
        await asyncio.sleep(0.02)
        if len(rig.client.state.checked - checked_before) >= 2:
            break
    new = rig.client.state.checked - checked_before
    assert len(new) == 2
    log = [r for r in rig.store.recent_sends() if r["source"] == "auto"]
    assert {r["location_id"] for r in log} == new and all(r["status"] == "sent" for r in log)
    for _ in range(20):  # the cap holds it there
        clock.advance(5)
        await asyncio.sleep(0.02)
    assert len(rig.client.state.checked - checked_before) == 2 and auto.waiting == "Hourly cap reached"


async def test_auto_api(server: MultiServer, tmp_path: Path) -> None:
    svc = Service(make_config(server, tmp_path))
    await svc.start()
    try:
        await asyncio.wait_for(svc.client.synced.wait(), 30)
        await svc.tracker.refresh()
        transport = httpx.ASGITransport(app=create_app(svc))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            status = (await c.get("/api/auto")).json()
            assert status["settings"]["enabled"] is False and status["waiting"] == "Paused"
            assert status["candidates"] > 0
            assert (await c.post("/api/auto", json={"enabled": True})).status_code == 403
            r = await c.post("/api/auto", json={"strategy": "bogus"}, headers={"X-Standin": "1"})
            assert r.status_code == 400 and "strategy" in r.json()["detail"]
            r = await c.post("/api/auto", json={"enabled": True, "interval_minutes": 45}, headers={"X-Standin": "1"})
            body = r.json()
            assert body["settings"]["enabled"] and body["seconds_to_next"] > 0
            assert (await c.get("/api/status")).json()["auto"]["enabled"] is True
    finally:
        await svc.stop()
