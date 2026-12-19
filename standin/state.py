"""In-memory picture of the stand-in slot, as reported by the server."""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, NamedTuple


class ItemFlags(enum.IntFlag):
    """NetworkItem.flags, see docs/network protocol.md#NetworkItem."""
    FILLER = 0
    PROGRESSION = 0b001
    USEFUL = 0b010
    TRAP = 0b100


def classification_label(flags: int) -> str:
    """Single label for sorting/filtering; progression wins over useful wins over trap."""
    if flags & ItemFlags.PROGRESSION:
        return "progression"
    if flags & ItemFlags.USEFUL:
        return "useful"
    if flags & ItemFlags.TRAP:
        return "trap"
    return "filler"


class Item(NamedTuple):
    """A NetworkItem in plain form (decoupled from AP's class for easy JSON)."""
    item: int
    location: int
    player: int
    flags: int


@dataclass
class PlayerInfo:
    slot: int
    team: int
    name: str
    alias: str
    game: str
    type: int = 1  # SlotType: 0 spectator, 1 player, 2 group
    group_members: list[int] = field(default_factory=list)


@dataclass
class GameNames:
    items: dict[int, str] = field(default_factory=dict)
    locations: dict[int, str] = field(default_factory=dict)
    checksum: str | None = None


@dataclass
class SlotState:
    # From RoomInfo
    server_version: tuple[int, int, int] | None = None
    generator_version: tuple[int, int, int] | None = None
    seed_name: str | None = None
    datapackage_checksums: dict[str, str] = field(default_factory=dict)
    permissions: dict[str, int] = field(default_factory=dict)

    # From Connected / RoomUpdate
    team: int | None = None
    slot: int | None = None
    players: dict[int, PlayerInfo] = field(default_factory=dict)
    missing: set[int] = field(default_factory=set)
    checked: set[int] = field(default_factory=set)
    slot_data: dict[str, Any] = field(default_factory=dict)
    hint_points: int = 0

    # From ReceivedItems (index-ordered, includes own-world items and start inventory)
    received: list[Item] = field(default_factory=list)

    # From LocationInfo: our location id -> what is there (player = receiver)
    scouts: dict[int, Item] = field(default_factory=dict)

    # From DataPackage
    names: dict[str, GameNames] = field(default_factory=dict)

    @property
    def game(self) -> str | None:
        if self.slot is None or self.slot not in self.players:
            return None
        return self.players[self.slot].game

    @property
    def all_locations(self) -> set[int]:
        return self.missing | self.checked

    @property
    def fully_scouted(self) -> bool:
        return self.slot is not None and self.missing <= self.scouts.keys()

    def player_name(self, slot: int) -> str:
        info = self.players.get(slot)
        if info is None:
            return "Server" if slot == 0 else f"Player {slot}"
        return info.alias or info.name

    def item_name(self, receiver: int, item_id: int) -> str:
        info = self.players.get(receiver)
        game = info.game if info else None
        names = self.names.get(game) if game else None
        return names.items.get(item_id, f"Unknown item {item_id}") if names else f"Unknown item {item_id}"

    def location_name(self, location_id: int, owner: int | None = None) -> str:
        owner = self.slot if owner is None else owner
        info = self.players.get(owner) if owner is not None else None
        names = self.names.get(info.game) if info else None
        return names.locations.get(location_id, f"Unknown location {location_id}") if names else \
            f"Unknown location {location_id}"

    def describe_missing(self) -> list[dict[str, Any]]:
        """Rows for every missing location: name, item, receiver, classification."""
        rows = []
        for loc in sorted(self.missing):
            scout = self.scouts.get(loc)
            row: dict[str, Any] = {"location_id": loc, "location": self.location_name(loc)}
            if scout is None:
                row.update(item=None, receiver=None, receiver_slot=None, flags=None, classification=None)
            else:
                row.update(
                    item=self.item_name(scout.player, scout.item),
                    item_id=scout.item,
                    receiver=self.player_name(scout.player),
                    receiver_slot=scout.player,
                    flags=scout.flags,
                    classification=classification_label(scout.flags),
                )
            rows.append(row)
        return rows
