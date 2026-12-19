from __future__ import annotations

from pathlib import Path

import pytest

from standin.config import ConfigError, load_config
from standin.room import RoomError, parse_room_url

from .support import PLAYERS_DIR


def test_parse_room_url() -> None:
    ref = parse_room_url("https://archipelago.gg/room/AbC-d_9")
    assert ref.host == "archipelago.gg"
    assert ref.status_url == "https://archipelago.gg/api/room_status/AbC-d_9"
    assert ref.page_url == "https://archipelago.gg/room/AbC-d_9"
    for bad in ("archipelago.gg:38281", "https://archipelago.gg/seed/abc", "ftp://x/room/a"):
        with pytest.raises(RoomError):
            parse_room_url(bad)


def test_game_from_player_yaml(tmp_path: Path) -> None:
    cfg_path = tmp_path / "c.yaml"
    cfg_path.write_text(f"slot: AbsentFox\nserver: localhost:1\nplayer_yaml: {PLAYERS_DIR / '1_absent_tunic.yaml'}\n")
    cfg = load_config(cfg_path, env={})
    assert cfg.game == "TUNIC"
    assert cfg.dry_run is True


def test_env_overrides(tmp_path: Path) -> None:
    cfg = load_config(None, env={"STANDIN_SLOT": "X", "STANDIN_GAME": "TUNIC",
                                 "STANDIN_ROOM_URL": "https://archipelago.gg/room/abc", "STANDIN_DRY_RUN": "no"})
    assert cfg.slot == "X" and cfg.dry_run is False and cfg.server is None


def test_config_errors(tmp_path: Path) -> None:
    # Connection settings are optional (set up in the web UI), but reported as missing.
    assert load_config(None, env={}).connection_problems() == [
        "Set a room link or a server address", "Choose the slot to stand in for",
        "Set the slot's game (or pick a player file or room that names it)"]
    assert load_config(None, env={"STANDIN_SLOT": "X", "STANDIN_GAME": "TUNIC",
                                  "STANDIN_SERVER": "a:1"}).connection_problems() == []
    assert load_config(None, env={"STANDIN_WEB_PASSWORD": ""}).web_password is None
    p = tmp_path / "c.yaml"
    p.write_text("slot: X\nserver: a:1\ngame: TUNIC\ntypo_key: 1\n")
    with pytest.raises(ConfigError):
        load_config(p, env={})
