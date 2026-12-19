"""Stage 2 end to end: logic on a live connection, simulated spheres vs. what really happens."""
from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from standin.client import StandinClient
from standin.state import ItemFlags
from standin.tracker import LogicTracker

from .conftest import make_config, running
from .support import BUDDY, FINDER, MultiServer


@pytest.fixture
async def tracker(standin: StandinClient) -> AsyncIterator[LogicTracker]:
    t = LogicTracker(standin)
    t.start()
    await t.refresh()
    assert t.status == "ready", (t.error, t.error_details)
    try:
        yield t
    finally:
        await t.stop()


def _slot(client: StandinClient, name: str) -> int:
    return next(p.slot for p in client.state.players.values() if p.name == name)


async def test_rows_have_logic_columns(tracker: LogicTracker) -> None:
    rows = tracker.rows()
    assert len(rows) == len(tracker.client.state.missing)
    statuses = {r["logic"] for r in rows}
    assert statuses == {"in_logic", "later", "blocked"}
    assert all((r["sphere"] == 0) == r["in_logic"] for r in rows)
    assert tracker.world is not None and tracker.world.report.mode == "slot_data"


async def test_simulated_spheres_match_reality(tracker: LogicTracker, standin: StandinClient) -> None:
    """Send sphere 0 for real, repeatedly: the new sphere 0 must be exactly the predicted sphere 1."""
    ev = await tracker.refresh()
    assert ev is not None
    initially_blocked = set(ev.unreachable)
    rounds = 0
    while ev.in_logic:
        predicted = {loc for loc, s in ev.sphere.items() if s == 1}
        await standin.send_checks(sorted(ev.in_logic))
        ev = await tracker.refresh()
        assert ev is not None and ev.in_logic == predicted, f"round {rounds}"
        rounds += 1
    assert rounds >= 3
    # What is left is exactly what needed other players' items from the start.
    assert set(standin.state.missing) == initially_blocked


async def test_items_from_other_worlds_count_once_received(tracker: LogicTracker, standin: StandinClient,
                                                           server: MultiServer, tmp_path: Path) -> None:
    ev = await tracker.refresh()
    assert ev is not None and ev.unreachable
    me = standin.state.slot
    for name, game in ((FINDER, "ChecksFinder"), (BUDDY, "APQuest")):
        other = StandinClient(make_config(server, tmp_path, slot=name, game=game))
        async with running(other):
            ours = [loc for loc, s in other.state.scouts.items() if s.player == me]
            if ours:
                await other.send_checks(ours)
    ev = await tracker.refresh()
    assert ev is not None and not ev.unreachable


async def test_plan_stays_in_logic_when_executed(tracker: LogicTracker, standin: StandinClient) -> None:
    ev = await tracker.refresh()
    assert ev is not None
    target = max(ev.sphere, key=lambda loc: (ev.sphere[loc], loc))
    plan = await tracker.plan_target(target)
    assert plan and plan[-1] == target and ev.sphere[target] > 0
    assert len(plan) < len(ev.up_to_sphere(ev.sphere[target]))  # much cheaper than sending whole spheres
    for loc in plan:
        now = await tracker.refresh()
        assert now is not None and loc in now.in_logic, f"{loc} not in logic when its turn came"
        await standin.send_checks([loc])
    assert target in standin.state.checked


async def test_unblock_player(tracker: LogicTracker, standin: StandinClient) -> None:
    buddy = _slot(standin, BUDDY)
    options = await tracker.unblock(buddy)
    assert options
    scouts = standin.state.scouts
    for opt in options:
        assert opt.plan[-1] == opt.target
        assert scouts[opt.target].player == buddy and scouts[opt.target].flags & ItemFlags.PROGRESSION
    assert [len(o.plan) for o in options] == sorted(len(o.plan) for o in options)


async def test_build_error_is_reported_not_raised(server: MultiServer, tmp_path: Path) -> None:
    # Wrong apworld expectations: pretend the user forced an option that removes locations.
    cfg = make_config(server, tmp_path)
    client = StandinClient(cfg)
    async with running(client):
        client.state.missing.add(1)  # a location id our rebuilt world cannot have
        t = LogicTracker(client)
        t.start()
        try:
            await t.refresh()
            assert t.status == "error" and "lacks 1" in (t.error or "")
            assert t.rows() and all(r["logic"] == "unknown" for r in t.rows())
        finally:
            await t.stop()
