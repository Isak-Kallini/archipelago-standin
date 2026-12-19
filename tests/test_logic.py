"""Stage 2: rebuilding the world and computing logic/spheres, checked against the generator."""
from __future__ import annotations

import pytest

from standin.logic import LogicBuildError, LogicWorld, build_logic, parse_spoiler_options, receivers_for
from standin.state import Item, ItemFlags, PlayerInfo

from .support import ABSENT, BUDDY, FINDER, PLAYERS, PLAYERS_DIR, Generated, read_multidata, spoiler_playthrough

SLOT = {name: i + 1 for i, name in enumerate(PLAYERS)}  # Generate assigns slots in file order


@pytest.fixture(scope="session")
def multidata(generated: Generated) -> dict:
    return read_multidata(generated.multidata)


def _scouts(multidata: dict, slot: int) -> dict[int, Item]:
    return {loc: Item(item, loc, player, flags) for loc, (item, player, flags) in multidata["locations"][slot].items()}


@pytest.fixture(scope="session")
def tunic(multidata: dict) -> LogicWorld:
    slot = SLOT[ABSENT]
    return build_logic(game="TUNIC", slot_name=ABSENT, slot_data=multidata["slot_data"][slot],
                       server_locations=multidata["locations"][slot].keys())


def test_tunic_rebuilds_exactly_from_slot_data(tunic: LogicWorld, multidata: dict) -> None:
    assert tunic.report.mode == "slot_data"
    assert tunic.report.exact, tunic.report.warnings
    assert set(tunic.location_by_id) == set(multidata["locations"][SLOT[ABSENT]])
    # entrance rando really came from slot_data, not from a fresh roll
    assert tunic.world.using_ut is True


def test_spoiler_playthrough_is_reachable_with_prior_items(tunic: LogicWorld, generated: Generated) -> None:
    """Every TUNIC location in playthrough sphere k is reachable holding the TUNIC items of spheres < k."""
    name_to_id = tunic.world.item_name_to_id
    playthrough = spoiler_playthrough(generated.spoiler)
    assert len(playthrough) > 3
    held: list[Item] = []
    checked = 0
    for k in sorted(playthrough):
        state = tunic.base_state(held)
        for loc_name, owner, _item, _receiver in playthrough[k]:
            if owner != ABSENT:
                continue
            loc = tunic.multiworld.get_location(loc_name, 1)
            assert loc.can_reach(state), f"sphere {k}: {loc_name} not reachable with prior items"
            checked += 1
        for _loc, _owner, item, receiver in playthrough[k]:
            if receiver == ABSENT and item in name_to_id:  # skip events
                held.append(Item(name_to_id[item], -1, 0, ItemFlags.PROGRESSION))
    assert checked > 10


def test_spoiler_sphere_one_is_in_logic_from_the_start(tunic: LogicWorld, multidata: dict,
                                                       generated: Generated) -> None:
    slot = SLOT[ABSENT]
    missing = set(multidata["locations"][slot])
    ev = tunic.evaluate(received=[], missing=missing, scouts=_scouts(multidata, slot), receivers={slot})
    first = [loc for loc, owner, _i, _r in spoiler_playthrough(generated.spoiler)[1] if owner == ABSENT]
    ids = {tunic.multiworld.get_location(n, 1).address for n in first}
    assert ids and ids <= ev.in_logic
    assert ev.max_sphere >= 2
    # Every location is either in a sphere or unreachable, never both.
    assert set(ev.sphere) | ev.unreachable == missing and not set(ev.sphere) & ev.unreachable


def test_unreachable_locations_need_items_from_other_players(tunic: LogicWorld, multidata: dict) -> None:
    """If we also 'receive' every TUNIC item placed in the other worlds, nothing stays unreachable."""
    slot = SLOT[ABSENT]
    missing = set(multidata["locations"][slot])
    scouts = _scouts(multidata, slot)
    ev = tunic.evaluate(received=[], missing=missing, scouts=scouts, receivers={slot})
    assert ev.unreachable
    from_others = [Item(item, loc, owner, flags)
                   for owner, locs in multidata["locations"].items() if owner != slot
                   for loc, (item, receiver, flags) in locs.items() if receiver == slot]
    ev2 = tunic.evaluate(received=from_others, missing=missing, scouts=scouts, receivers={slot})
    assert not ev2.unreachable


def test_plan_for_target_is_minimal_and_in_logic(tunic: LogicWorld, multidata: dict) -> None:
    slot = SLOT[ABSENT]
    missing = set(multidata["locations"][slot])
    scouts = _scouts(multidata, slot)
    ev = tunic.evaluate(received=[], missing=missing, scouts=scouts, receivers={slot})
    target = max(ev.sphere, key=lambda loc: (ev.sphere[loc], loc))
    plan = tunic.plan_for_target(target, ev, received=[], scouts=scouts)
    assert plan[-1] == target and len(plan) > 1

    def in_logic_sequence(seq: list[int]) -> bool:
        received: list[Item] = []
        for loc in seq:
            if not tunic.location_by_id[loc].can_reach(tunic.base_state(received)):
                return False
            if scouts[loc].player == slot:
                received.append(scouts[loc])
        return True

    assert in_logic_sequence(plan)
    # Every step except the target is needed: dropping it breaks the sequence.
    for i in range(len(plan) - 1):
        assert not in_logic_sequence(plan[:i] + plan[i + 1:]), f"step {i} ({plan[i]}) is not needed"
    assert tunic.plan_for_target(min(ev.in_logic), ev, received=[], scouts=scouts) == [min(ev.in_logic)]
    assert tunic.plan_for_target(min(ev.unreachable), ev, received=[], scouts=scouts) == []
    assert ev.up_to_sphere(1) == sorted((loc for loc, s in ev.sphere.items() if s <= 1),
                                        key=lambda loc: (ev.sphere[loc], loc))


@pytest.mark.parametrize("name, game, yaml_file", [(BUDDY, "APQuest", "2_apquest.yaml"),
                                                    (FINDER, "ChecksFinder", "3_checksfinder.yaml")])
def test_yaml_mode_for_other_games(multidata: dict, name: str, game: str, yaml_file: str) -> None:
    slot = SLOT[name]
    world = build_logic(game=game, slot_name=name, slot_data=multidata["slot_data"][slot],
                        server_locations=multidata["locations"][slot].keys(), player_yaml=PLAYERS_DIR / yaml_file)
    assert world.report.mode == "yaml"
    assert not world.report.unresolved_random_options
    assert set(multidata["locations"][slot]) <= set(world.location_by_id)
    ev = world.evaluate(received=[], missing=set(multidata["locations"][slot]),
                        scouts=_scouts(multidata, slot), receivers={slot})
    assert ev.in_logic


def test_tunic_yaml_mode_flags_random_options_and_is_inexact(multidata: dict, generated: Generated) -> None:
    slot = SLOT[ABSENT]
    yaml_path = PLAYERS_DIR / "1_absent_tunic.yaml"
    world = build_logic(game="TUNIC", slot_name=ABSENT, slot_data=None,
                        server_locations=multidata["locations"][slot].keys(), player_yaml=yaml_path)
    assert world.report.mode == "yaml" and not world.report.exact
    assert world.report.unresolved_random_options == ["keys_behind_bosses"]

    rolled = parse_spoiler_options(generated.spoiler.read_text(encoding="utf-8-sig"), ABSENT, "TUNIC")
    assert rolled["keys_behind_bosses"] == "Yes" and rolled["entrance_rando"] == "Yes"
    world = build_logic(game="TUNIC", slot_name=ABSENT, slot_data=None,
                        server_locations=multidata["locations"][slot].keys(), player_yaml=yaml_path,
                        option_overrides=rolled)
    assert world.report.unresolved_random_options == []
    assert world.world.options.keys_behind_bosses.value == 1
    assert not world.report.exact  # still: entrance pairings can only come from slot_data


def test_every_spoiler_option_value_parses(generated: Generated, multidata: dict) -> None:
    for name, game in ((ABSENT, "TUNIC"), (BUDDY, "APQuest"), (FINDER, "ChecksFinder")):
        rolled = parse_spoiler_options(generated.spoiler.read_text(encoding="utf-8-sig"), name, game)
        assert rolled
        build_logic(game=game, slot_name=name, slot_data=multidata["slot_data"][SLOT[name]],
                    server_locations=multidata["locations"][SLOT[name]].keys(), option_overrides=rolled)


def test_location_mismatch_is_an_error(multidata: dict) -> None:
    slot = SLOT[ABSENT]
    with pytest.raises(LogicBuildError) as e:
        build_logic(game="TUNIC", slot_name=ABSENT, slot_data=multidata["slot_data"][slot],
                    server_locations=set(multidata["locations"][slot]) | {1}, )
    assert "lacks 1" in str(e.value)

    # Extra locations in the rebuild (here: shuffled fuses the server does not have) are only a warning.
    world = build_logic(game="TUNIC", slot_name=ABSENT, slot_data={**multidata["slot_data"][slot], "shuffle_fuses": 1},
                        server_locations=multidata["locations"][slot].keys())
    assert world.report.extra_locations and any("ignored" in w for w in world.report.warnings)


def test_unknown_item_and_game_are_errors(tunic: LogicWorld) -> None:
    with pytest.raises(LogicBuildError, match="unknown"):
        tunic.base_state([Item(1, -1, 0, 0)])
    with pytest.raises(LogicBuildError, match="no world installed"):
        build_logic(game="Not A Real Game", slot_name="x", slot_data={}, server_locations=[])


def test_receivers_include_item_link_groups() -> None:
    players = {1: PlayerInfo(1, 0, "A", "A", "TUNIC"), 2: PlayerInfo(2, 0, "B", "B", "TUNIC"),
               3: PlayerInfo(3, 0, "Link", "Link", "TUNIC", type=2, group_members=[1, 2])}
    assert receivers_for(1, players) == {1, 3}
    assert receivers_for(2, {k: v for k, v in players.items() if k != 3}) == {2}


def test_ut_version_shim_only_exposes_version_and_is_removed() -> None:
    import importlib
    import sys
    import types

    from standin.logic import _ut_version_shim
    assert "worlds.tracker" not in sys.modules
    with _ut_version_shim() as shim:
        assert shim is not None
        from worlds.tracker import UT_VERSION_TUPLE  # type: ignore[import-not-found]
        assert UT_VERSION_TUPLE >= (0, 3, 8) and shim.accessed
        with pytest.raises(LogicBuildError, match="TrackerCore"):
            getattr(sys.modules["worlds.tracker"], "TrackerCore")
        with pytest.raises(ImportError):
            importlib.import_module("worlds.tracker.TrackerClient")
    assert "worlds.tracker" not in sys.modules

    real = types.ModuleType("worlds.tracker")  # a real UT install is never shadowed
    sys.modules["worlds.tracker"] = real
    try:
        with _ut_version_shim() as shim:
            assert shim is None and sys.modules["worlds.tracker"] is real
    finally:
        del sys.modules["worlds.tracker"]


def test_tunic_build_does_not_touch_ut(tunic: LogicWorld) -> None:
    assert tunic.report.notes == []


def test_quiet_logging_overlaps_without_sticking_and_keeps_our_logs() -> None:
    """A build and an apworld load can be quiet at the same time on different threads, and
    finish in either order; the service's own logger stays audible throughout."""
    import logging

    from standin.logic import _quiet_logging

    root, ours = logging.getLogger(), logging.getLogger("standin")
    saved = (root.level, ours.level)
    root.setLevel(logging.INFO)
    ours.setLevel(logging.NOTSET)
    try:
        build, load = _quiet_logging(logging.ERROR), _quiet_logging(logging.CRITICAL)
        build.__enter__()
        load.__enter__()
        assert root.level >= logging.ERROR
        assert logging.getLogger("standin.sender").isEnabledFor(logging.INFO)
        build.__exit__(None, None, None)  # the first one in leaves first
        assert root.level == logging.CRITICAL
        load.__exit__(None, None, None)
        assert (root.level, ours.level) == (logging.INFO, logging.NOTSET)
    finally:
        root.setLevel(saved[0])
        ours.setLevel(saved[1])
