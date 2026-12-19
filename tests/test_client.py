"""Stage 1: protocol client + scouting against a real local MultiServer."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from standin.client import ConnectionRefused, NotSendable, StandinClient
from standin.state import ItemFlags

from .conftest import make_config, running
from .support import ABSENT, BUDDY, Generated, MultiServer, spoiler_locations


async def test_connects_as_game_client_and_scouts_everything(standin: StandinClient, generated: Generated,
                                                             server: MultiServer) -> None:
    st = standin.state
    assert st.game == "TUNIC"
    assert st.checked == set()
    assert st.missing and st.missing == set(st.scouts)

    # The spoiler also lists event locations (no id, never on the server); keep only real ones.
    real = set(st.names["TUNIC"].locations.values())
    expected = {loc: v for (loc, owner), v in spoiler_locations(generated.spoiler).items()
                if owner == ABSENT and loc in real}
    assert len(expected) == len(st.missing)
    got = {row["location"]: (row["item"], row["receiver"]) for row in st.describe_missing()}
    assert got == expected

    # Scouting must not have created hints, and we joined as a player (not a tracker).
    log = server.log()
    assert "playing TUNIC has joined" in log
    assert "[Hint]" not in log


async def test_only_sends_what_a_plain_game_client_sends(server: MultiServer, tmp_path: Path) -> None:
    """The safety invariants in AGENTS.md, as seen on the wire."""
    client = StandinClient(make_config(server, tmp_path))
    sent: list[dict] = []
    real_send = client._send

    async def recording(msgs):  # type: ignore[no-untyped-def]
        sent.extend(msgs)
        await real_send(msgs)
    client._send = recording  # type: ignore[method-assign]
    async with running(client):
        pass
    cmds = {m["cmd"] for m in sent}
    assert cmds <= {"Connect", "GetDataPackage", "LocationScouts", "Sync"}
    (connect,) = [m for m in sent if m["cmd"] == "Connect"]
    assert connect["game"] == "TUNIC" and connect["tags"] == [] and connect["items_handling"] == 0b111
    scouts = [m for m in sent if m["cmd"] == "LocationScouts"]
    assert scouts and all(m["create_as_hint"] == 0 for m in scouts)


async def test_received_items_include_own_world_and_start_inventory(standin: StandinClient) -> None:
    # Nothing has been checked yet, so received == starting inventory (possibly empty) and nothing else.
    assert all(i.location < 0 or i.player == 0 for i in standin.state.received)


async def test_wrong_game_is_refused(server: MultiServer, tmp_path: Path) -> None:
    client = StandinClient(make_config(server, tmp_path, game="APQuest"), stop_on_refusal=True)
    with pytest.raises(ConnectionRefused) as e:
        async with running(client):
            pass
    assert "InvalidGame" in e.value.errors


async def test_wrong_password_is_refused(server: MultiServer, tmp_path: Path) -> None:
    client = StandinClient(make_config(server, tmp_path, password="nope"), stop_on_refusal=True)
    with pytest.raises(ConnectionRefused) as e:
        async with running(client):
            pass
    assert "InvalidPassword" in e.value.errors


async def test_refuses_to_send_foreign_or_checked_locations(standin: StandinClient) -> None:
    with pytest.raises(NotSendable):
        await standin.send_checks([123456789])
    with pytest.raises(NotSendable):
        await standin.send_checks(["1"])  # type: ignore[list-item]
    with pytest.raises(PermissionError):
        await standin._send([{"cmd": "StatusUpdate", "status": 30}])
    with pytest.raises(PermissionError):
        await standin._send([{"cmd": "Say", "text": "!release"}])
    with pytest.raises(PermissionError):
        await standin._send([{"cmd": "LocationScouts", "locations": [], "create_as_hint": 2}])


async def test_send_check_reaches_receiver(standin: StandinClient, server: MultiServer, tmp_path: Path) -> None:
    st = standin.state
    buddy_slot = next(p.slot for p in st.players.values() if p.name == BUDDY)
    loc, scout = next((loc, s) for loc, s in sorted(st.scouts.items()) if s.player == buddy_slot)

    receiver = StandinClient(make_config(server, tmp_path, slot=BUDDY, game="APQuest"))
    async with running(receiver):
        before = len(receiver.state.received)
        await standin.send_checks([loc])
        assert loc in st.checked and loc not in st.missing and loc not in st.scouts
        for _ in range(100):
            if len(receiver.state.received) > before:
                break
            await asyncio.sleep(0.05)
        got = receiver.state.received[before:]
        assert [(i.item, i.location, i.player) for i in got] == [(scout.item, loc, st.slot)]

    # Sending it again is refused locally: it is no longer missing.
    with pytest.raises(NotSendable):
        await standin.send_checks([loc])
    assert "sent" in server.log()


async def test_own_world_item_comes_back_as_received(standin: StandinClient) -> None:
    st = standin.state
    loc, scout = next((loc, s) for loc, s in sorted(st.scouts.items()) if s.player == st.slot)
    before = len(st.received)
    await standin.send_checks([loc])
    for _ in range(100):
        if len(st.received) > before:
            break
        await asyncio.sleep(0.05)
    assert st.received[before:] and st.received[-1].location == loc and st.received[-1].item == scout.item


async def test_resyncs_after_server_restart(standin: StandinClient, server: MultiServer) -> None:
    st = standin.state
    loc = min(st.missing)
    await standin.send_checks([loc])
    received_before = list(st.received)
    events: list[str] = []
    standin.add_listener(lambda event, data: events.append(event))

    await asyncio.to_thread(server.restart)
    for _ in range(600):  # the disconnect must be noticed, then a fresh login and sync
        if "disconnected" in events and "synced" in events[events.index("disconnected"):]:
            break
        await asyncio.sleep(0.05)
    assert "disconnected" in events and "synced" in events[events.index("disconnected"):], events

    # The server reloaded its save: the check survived, and our state was rebuilt from the new session.
    assert loc in st.checked and loc not in st.missing
    assert st.received == received_before
    assert st.missing == set(st.scouts)


def test_flags_are_classified() -> None:
    from standin.state import classification_label
    assert classification_label(ItemFlags.PROGRESSION | ItemFlags.USEFUL) == "progression"
    assert classification_label(ItemFlags.USEFUL) == "useful"
    assert classification_label(ItemFlags.TRAP) == "trap"
    assert classification_label(0) == "filler"
