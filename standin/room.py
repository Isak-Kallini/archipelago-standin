"""Resolve an archipelago.gg (WebHost) room URL to its current server address.

WebHost rooms get a new port when they are restarted after going idle. The room
page (``/room/<id>``) wakes the room up, and ``/api/room_status/<id>`` reports
``last_port``. We do what a player does: open the room page, then read the port.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import ssl
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import certifi

log = logging.getLogger(__name__)

_ROOM_RE = re.compile(r"^/room/(?P<id>[A-Za-z0-9_-]+)/?$")
_USER_AGENT = "archipelago-standin/0.1"


class RoomError(RuntimeError):
    pass


@dataclass(frozen=True)
class RoomRef:
    base: str  # e.g. https://archipelago.gg
    host: str  # e.g. archipelago.gg
    room_id: str

    @property
    def page_url(self) -> str:
        return f"{self.base}/room/{self.room_id}"

    @property
    def status_url(self) -> str:
        return f"{self.base}/api/room_status/{self.room_id}"


def parse_room_url(url: str) -> RoomRef:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RoomError(f"not a room URL: {url!r}")
    match = _ROOM_RE.match(parsed.path)
    if not match:
        raise RoomError(f"not a room URL (expected /room/<id>): {url!r}")
    return RoomRef(base=f"{parsed.scheme}://{parsed.netloc}", host=parsed.hostname, room_id=match["id"])


def _get(url: str, timeout: float = 20.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    ctx = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:  # noqa: S310 (http/https only)
        return resp.read()


async def resolve_room(url: str, wake: bool = True) -> str:
    """Return ``host:port`` for the room, waking it first if requested."""
    ref = parse_room_url(url)
    if wake:
        try:
            await asyncio.to_thread(_get, ref.page_url)
        except Exception as e:  # waking is best effort; the status call decides
            log.warning("could not open room page %s: %s", ref.page_url, e)
    try:
        status = json.loads(await asyncio.to_thread(_get, ref.status_url))
    except Exception as e:
        raise RoomError(f"could not read room status from {ref.status_url}: {e}") from e
    port = status.get("last_port")
    if not isinstance(port, int) or port <= 0:
        raise RoomError(f"room {ref.room_id} has no port yet (last_port={port!r})")
    return f"{ref.host}:{port}"


async def room_players(url: str) -> dict[str, Any]:
    """Slots in the room (name and game) and its last known address.

    Reads only the room's status API: it does not open the room page or connect, so it
    neither wakes the room nor announces anyone in it.
    """
    ref = parse_room_url(url)
    try:
        status = json.loads(await asyncio.to_thread(_get, ref.status_url))
    except Exception as e:
        raise RoomError(f"could not read room status from {ref.status_url}: {e}") from e
    players = [{"name": p[0], "game": p[1]} for p in status.get("players") or []
               if isinstance(p, (list, tuple)) and len(p) >= 2]
    if not players:
        raise RoomError("the room status lists no players")
    port = status.get("last_port")
    return {"players": players, "server": f"{ref.host}:{port}" if isinstance(port, int) and port > 0 else None}
