"""Archipelago network client that connects *as* the stand-in slot.

It is a normal game client: real game name, no Tracker/TextOnly/HintGame tags
(MultiServer marks those ``no_locations`` and refuses their LocationChecks), and
``items_handling = 0b111`` so ReceivedItems carries the full inventory: items from
other worlds, items from our own world, and the starting inventory.

Hard safety rules live in this module:

* the only outgoing commands are in ``_ALLOWED_CMDS``; ``StatusUpdate`` (goal),
  ``Say`` (``!release`` etc.), ``CreateHints`` and hint-creating scouts are refused;
* ``LocationChecks`` may only contain ids the server currently lists as missing for
  this slot, which by construction are this slot's own locations.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import ssl
import uuid
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import certifi
import websockets

from . import apenv
from .config import Config
from .room import resolve_room
from .state import GameNames, Item, PlayerInfo, SlotState

log = logging.getLogger(__name__)

ITEMS_HANDLING_ALL = 0b111
_ALLOWED_CMDS = frozenset({"Connect", "GetDataPackage", "LocationScouts", "LocationChecks", "Sync"})
# Refusals that will not fix themselves by retrying quickly (bad config, wrong version).
_CONFIG_REFUSALS = frozenset({"InvalidSlot", "InvalidGame", "InvalidPassword",
                              "IncompatibleVersion", "InvalidItemsHandling"})

Listener = Callable[[str, dict[str, Any]], Awaitable[None] | None]


class ConnectionRefused(RuntimeError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__(f"server refused connection: {', '.join(errors) or 'unknown reason'}")


class NotSendable(ValueError):
    """Raised when asked to send something that is not one of our missing locations."""


class NotReady(RuntimeError):
    pass


class Unconfirmed(RuntimeError):
    """LocationChecks went out, but the server did not confirm them (timeout or disconnect).

    The checks may or may not have been applied; the next RoomUpdate or reconnect tells.
    """


class StandinClient:
    def __init__(self, config: Config, *, reconnect_delay: tuple[float, float] = (2.0, 60.0),
                 refused_delay: float = 300.0, stop_on_refusal: bool = False):
        apenv.init(config.ap_path, user_dir=Path(config.data_dir) / "archipelago")
        import NetUtils  # type: ignore[import-not-found]
        self._encode = NetUtils.encode
        self._decode = NetUtils.decode
        self.config = config
        self.state = SlotState()
        self.connected = asyncio.Event()   # Connected received on the current socket
        self.synced = asyncio.Event()      # ...and every missing location has been scouted
        self.last_error: str | None = None
        self.address: str | None = None
        self._socket: Any = None
        self._listeners: list[Listener] = []
        self._stopping = False
        self._connect_sent = False
        self._pending_datapackage: set[str] = set()
        self._reconnect_delay = reconnect_delay
        self._refused_delay = refused_delay
        self._stop_on_refusal = stop_on_refusal
        self._checked_waiters: list[tuple[set[int], asyncio.Future[None]]] = []
        self._version = apenv.ap_version()
        self._uuid = self._load_uuid()

    # ------------------------------------------------------------------ public API

    def add_listener(self, listener: Listener) -> None:
        """``listener(event, data)``; events: connected, disconnected, refused, items,
        checked, scouted, synced, error."""
        self._listeners.append(listener)

    async def run(self) -> None:
        """Connect and stay connected until ``stop()``; reconnects with backoff."""
        delay = self._reconnect_delay[0]
        while not self._stopping:
            try:
                await self._session()
                delay = self._reconnect_delay[0]  # clean disconnect after a working session
            except ConnectionRefused as e:
                self.last_error = str(e)
                await self._emit("refused", {"errors": e.errors})
                if self._stop_on_refusal:
                    raise
                if set(e.errors) & _CONFIG_REFUSALS:
                    delay = self._refused_delay
                log.error("%s; retrying in %.0fs", e, delay)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network errors, server restarts, room asleep...
                self.last_error = f"{type(e).__name__}: {e}"
                log.warning("connection failed: %s; retrying in %.0fs", self.last_error, delay)
                await self._emit("error", {"error": self.last_error})
            finally:
                await self._on_disconnect()
            if self._stopping:
                break
            await asyncio.sleep(delay * random.uniform(0.8, 1.2))
            delay = min(delay * 2, self._reconnect_delay[1])

    async def stop(self) -> None:
        self._stopping = True
        if self._socket is not None:
            await self._socket.close()

    async def wait_synced(self, timeout: float | None = None) -> None:
        await asyncio.wait_for(self.synced.wait(), timeout)

    async def send_checks(self, location_ids: Iterable[int], *, wait: bool = True,
                          timeout: float = 15.0) -> list[int]:
        """Send LocationChecks for our own missing locations.

        Every id must currently be in the server's missing list for this slot;
        otherwise nothing is sent (``NotSendable``/``NotReady``). With ``wait``, returns
        once the server has confirmed all of them via RoomUpdate, and raises
        ``Unconfirmed`` if that does not happen (they may still have been applied).
        """
        ids = list(dict.fromkeys(location_ids))
        if not ids:
            return []
        if not self.connected.is_set():
            raise NotReady("not connected to the server")
        bad = [i for i in ids if type(i) is not int or i not in self.state.missing]
        if bad:
            raise NotSendable(f"not missing locations of this slot: {bad}")
        fut: asyncio.Future[None] | None = None
        if wait:
            fut = asyncio.get_running_loop().create_future()
            self._checked_waiters.append((set(ids), fut))
        try:
            await self._send([{"cmd": "LocationChecks", "locations": ids}])
            if fut is not None:
                try:
                    await asyncio.wait_for(fut, timeout)
                except asyncio.TimeoutError:
                    raise Unconfirmed(f"the server did not confirm the checks within {timeout:.0f}s") from None
                except NotReady as e:
                    raise Unconfirmed(str(e)) from None
        finally:
            self._checked_waiters = [(s, f) for s, f in self._checked_waiters if f is not fut]
        return ids

    # ------------------------------------------------------------------ connection

    async def _resolve_uris(self) -> list[str]:
        if self.config.room_url:
            address = await resolve_room(self.config.room_url)
        else:
            assert self.config.server
            address = self.config.server
        if "://" in address:
            return [address.replace("archipelago://", "ws://")]
        host = urlparse(f"//{address}").hostname or ""
        if host in ("localhost", "::1") or host.startswith("127."):
            return [f"ws://{address}", f"wss://{address}"]
        return [f"wss://{address}", f"ws://{address}"]

    async def _open(self) -> Any:
        last: Exception | None = None
        for uri in await self._resolve_uris():
            parsed = urlparse(uri)
            if parsed.port is None:
                uri = f"{uri.rstrip('/')}:38281"
            try:
                ssl_ctx = ssl.create_default_context(cafile=certifi.where()) if uri.startswith("wss://") else None
                sock = await websockets.connect(uri, ssl=ssl_ctx, max_size=16 * 1024 * 1024,
                                                ping_interval=30, ping_timeout=60, open_timeout=20)
                self.address = uri
                log.info("connected to %s", uri)
                return sock
            except Exception as e:
                last = e
                log.debug("could not open %s: %s", uri, e)
        assert last is not None
        raise last

    async def _session(self) -> None:
        self._connect_sent = False
        self._pending_datapackage.clear()
        self._socket = await self._open()
        try:
            async for raw in self._socket:
                for msg in self._decode(raw):
                    await self._handle(msg)
        finally:
            with contextlib.suppress(Exception):
                await self._socket.close()

    async def _on_disconnect(self) -> None:
        was_connected = self.connected.is_set()
        self._socket = None
        self.connected.clear()
        self.synced.clear()
        for _, fut in self._checked_waiters:
            if not fut.done():
                fut.set_exception(NotReady("disconnected before the server confirmed the checks"))
        self._checked_waiters.clear()
        if was_connected:
            await self._emit("disconnected", {})

    async def _send(self, msgs: list[dict[str, Any]]) -> None:
        for msg in msgs:
            cmd = msg.get("cmd")
            if cmd not in _ALLOWED_CMDS:
                raise PermissionError(f"refusing to send {cmd!r}: not an allowed command")
            if cmd == "LocationScouts" and msg.get("create_as_hint", 0) != 0:
                raise PermissionError("refusing to create hints")
        if self._socket is None:
            raise NotReady("no socket")
        await self._socket.send(self._encode(msgs))

    # ------------------------------------------------------------------ handlers

    async def _handle(self, msg: dict[str, Any]) -> None:
        cmd = msg.get("cmd")
        handler = getattr(self, f"_on_{cmd}", None)
        if handler is not None:
            await handler(msg)
        elif cmd not in ("PrintJSON", "Bounced", "Retrieved", "SetReply"):
            log.debug("ignoring %s", cmd)

    async def _on_RoomInfo(self, msg: dict[str, Any]) -> None:
        st = self.state
        st.server_version = tuple(msg["version"]) if msg.get("version") else None  # type: ignore[assignment]
        st.generator_version = tuple(msg["generator_version"]) if msg.get("generator_version") else None  # type: ignore[assignment]
        st.seed_name = msg.get("seed_name")
        st.permissions = msg.get("permissions", {})
        st.datapackage_checksums = msg.get("datapackage_checksums", {})
        if st.generator_version and st.generator_version != self._version:
            log.warning("multiworld was generated with AP %s but this service runs AP %s",
                        ".".join(map(str, st.generator_version)), ".".join(map(str, self._version)))
        needed = []
        for game, checksum in st.datapackage_checksums.items():
            cached = self._load_cached_datapackage(game, checksum)
            if cached is not None:
                st.names[game] = cached
            else:
                needed.append(game)
        if needed:
            self._pending_datapackage = set(needed)
            await self._send([{"cmd": "GetDataPackage", "games": needed}])
        else:
            await self._send_connect()

    async def _on_DataPackage(self, msg: dict[str, Any]) -> None:
        for game, data in msg["data"]["games"].items():
            names = GameNames(
                items={int(v): k for k, v in data.get("item_name_to_id", {}).items()},
                locations={int(v): k for k, v in data.get("location_name_to_id", {}).items()},
                checksum=data.get("checksum"),
            )
            self.state.names[game] = names
            self._store_cached_datapackage(game, data)
            self._pending_datapackage.discard(game)
        if not self._pending_datapackage and not self._connect_sent:
            await self._send_connect()

    async def _send_connect(self) -> None:
        self._connect_sent = True
        major, minor, build = self._version
        await self._send([{
            "cmd": "Connect",
            "password": self.config.password,
            "game": self.config.game,
            "name": self.config.slot,
            "uuid": self._uuid,
            "version": {"major": major, "minor": minor, "build": build, "class": "Version"},
            "items_handling": ITEMS_HANDLING_ALL,
            "tags": [],
            "slot_data": True,
        }])

    async def _on_ConnectionRefused(self, msg: dict[str, Any]) -> None:
        raise ConnectionRefused(list(msg.get("errors", [])))

    async def _on_Connected(self, msg: dict[str, Any]) -> None:
        st = self.state
        st.team = msg["team"]
        st.slot = msg["slot"]
        st.missing = set(msg["missing_locations"])
        st.checked = set(msg["checked_locations"])
        st.slot_data = msg.get("slot_data") or {}
        st.hint_points = msg.get("hint_points", 0)
        self._set_players(msg.get("players", []), msg.get("slot_info", {}))
        # Drop scouts for locations that are no longer missing; keep the rest (they never change).
        st.scouts = {k: v for k, v in st.scouts.items() if k in st.missing}
        self.last_error = None
        self.connected.set()
        log.info("logged in as %s (slot %d, team %d): %d missing, %d checked",
                 self.config.slot, st.slot, st.team, len(st.missing), len(st.checked))
        await self._emit("connected", {"slot": st.slot, "team": st.team})
        to_scout = sorted(st.missing - st.scouts.keys())
        if to_scout:
            await self._send([{"cmd": "LocationScouts", "locations": to_scout, "create_as_hint": 0}])
        else:
            await self._maybe_synced()

    def _set_players(self, players: list[Any], slot_info: dict[str, Any]) -> None:
        st = self.state
        infos: dict[int, PlayerInfo] = {}
        for key, si in slot_info.items():
            slot = int(key)
            infos[slot] = PlayerInfo(slot=slot, team=st.team or 0, name=_f(si, "name"), alias=_f(si, "name"),
                                     game=_f(si, "game"), type=int(_f(si, "type")),
                                     group_members=list(_f(si, "group_members") or []))
        for p in players:
            if _f(p, "team") != st.team:
                continue
            slot = _f(p, "slot")
            if slot in infos:
                infos[slot].alias = _f(p, "alias") or infos[slot].name
        st.players = infos or st.players

    async def _on_RoomUpdate(self, msg: dict[str, Any]) -> None:
        st = self.state
        if "players" in msg:
            self._set_players(msg["players"], {str(k): v for k, v in _slot_info_from_players(st).items()})
        if "hint_points" in msg:
            st.hint_points = msg["hint_points"]
        if "checked_locations" in msg:
            new = set(msg["checked_locations"])
            st.checked |= new
            st.missing -= new
            for loc in new:
                st.scouts.pop(loc, None)
            for wanted, fut in self._checked_waiters:
                if not fut.done() and wanted <= st.checked:
                    fut.set_result(None)
            await self._emit("checked", {"locations": sorted(new)})

    async def _on_ReceivedItems(self, msg: dict[str, Any]) -> None:
        st = self.state
        index = msg["index"]
        items = [Item(int(_f(i, "item")), int(_f(i, "location")), int(_f(i, "player")), int(_f(i, "flags")))
                 for i in msg["items"]]
        if index == 0:
            st.received = items
        elif index == len(st.received):
            st.received.extend(items)
        else:
            log.warning("ReceivedItems index %d but we hold %d items; resyncing", index, len(st.received))
            await self._send([{"cmd": "Sync"}])
            return
        await self._emit("items", {"index": index, "count": len(items)})

    async def _on_LocationInfo(self, msg: dict[str, Any]) -> None:
        st = self.state
        for i in msg["locations"]:
            item = Item(int(_f(i, "item")), int(_f(i, "location")), int(_f(i, "player")), int(_f(i, "flags")))
            if item.location in st.missing:
                st.scouts[item.location] = item
        await self._emit("scouted", {"count": len(msg["locations"])})
        await self._maybe_synced()

    async def _maybe_synced(self) -> None:
        if self.connected.is_set() and self.state.fully_scouted and not self.synced.is_set():
            self.synced.set()
            await self._emit("synced", {})

    async def _on_InvalidPacket(self, msg: dict[str, Any]) -> None:
        self.last_error = f"InvalidPacket ({msg.get('original_cmd')}): {msg.get('text')}"
        log.error(self.last_error)
        await self._emit("error", {"error": self.last_error})

    # ------------------------------------------------------------------ plumbing

    async def _emit(self, event: str, data: dict[str, Any]) -> None:
        for listener in list(self._listeners):
            try:
                res = listener(event, data)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                log.exception("listener failed on %s", event)

    def _load_uuid(self) -> str:
        path = Path(self.config.data_dir) / "client_uuid"
        try:
            return path.read_text().strip()
        except FileNotFoundError:
            value = uuid.uuid4().hex
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value)
            return value

    def _dp_path(self, game: str, checksum: str) -> Path:
        safe = "".join(c if c.isalnum() else "_" for c in game)
        return Path(self.config.data_dir) / "datapackage" / f"{safe}_{checksum}.json"

    def _load_cached_datapackage(self, game: str, checksum: str | None) -> GameNames | None:
        if not checksum:
            return None
        try:
            data = json.loads(self._dp_path(game, checksum).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None
        return GameNames(items={int(v): k for k, v in data["item_name_to_id"].items()},
                         locations={int(v): k for k, v in data["location_name_to_id"].items()},
                         checksum=checksum)

    def _store_cached_datapackage(self, game: str, data: dict[str, Any]) -> None:
        checksum = data.get("checksum")
        if not checksum:
            return
        path = self._dp_path(game, checksum)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)


def _f(obj: Any, name: str) -> Any:
    """Field access for both decoded NamedTuples and plain dicts."""
    return obj[name] if isinstance(obj, dict) else getattr(obj, name)


def _slot_info_from_players(st: SlotState) -> dict[int, dict[str, Any]]:
    return {p.slot: {"name": p.name, "game": p.game, "type": p.type, "group_members": p.group_members}
            for p in st.players.values()}
