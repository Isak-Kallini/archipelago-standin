"""Service configuration.

Two layers:

* **Startup settings** (this file / environment, ``STANDIN_*``): ``data_dir``, ``ap_path``,
  ``web_host``, ``web_port``, ``web_password``, initial ``dry_run``.
* **Slot setup** (server/room, slot, game, password, player file, apworlds, spoiler, option
  overrides): edited in the web UI and saved in the data folder. Values for these in the
  config file or environment are used once, to seed the saved setup when there is none yet.

Example ``config.yaml``::

    room_url: https://archipelago.gg/room/AbCdEf   # or server: host:port
    slot: AbsentFox
    password: null
    player_yaml: ./players/AbsentFox.yaml
    apworlds: [./worlds/tunic.apworld]
    data_dir: ./data
    dry_run: true
"""
from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


class ConfigError(ValueError):
    pass


SETUP_FIELDS = ("server", "room_url", "slot", "game", "password", "player_yaml", "apworlds", "spoiler",
                "option_overrides")


@dataclass
class Config:
    slot: str | None = None
    server: str | None = None
    room_url: str | None = None
    game: str | None = None
    password: str | None = None
    player_yaml: Path | None = None
    apworlds: list[Path] = field(default_factory=list)
    data_dir: Path = Path("data")
    ap_path: Path | None = None
    expected_ap_version: str | None = None  # unused; accepted so older config files still load
    dry_run: bool = True
    # Logic fallback (worlds that cannot rebuild from slot_data): rolled values of options that
    # were random in the YAML. `spoiler` is parsed for this slot; `option_overrides` wins over it.
    spoiler: Path | None = None
    option_overrides: dict[str, Any] = field(default_factory=dict)
    # Web UI. Set web_password whenever the port is reachable by anyone but you.
    web_host: str = "127.0.0.1"
    web_port: int = 8080
    web_password: str | None = None

    def __post_init__(self) -> None:
        if self.player_yaml is not None:
            self.player_yaml = Path(self.player_yaml)
        self.apworlds = [Path(p) for p in self.apworlds]
        self.data_dir = Path(self.data_dir)
        if self.ap_path is not None:
            self.ap_path = Path(self.ap_path)
        if self.spoiler is not None:
            self.spoiler = Path(self.spoiler)
        if not isinstance(self.option_overrides, dict):
            raise ConfigError("`option_overrides` must be a mapping of option name to value")
        for name in ("server", "room_url", "slot", "game", "password", "web_password"):
            if getattr(self, name) == "":
                setattr(self, name, None)
        if not self.game and self.player_yaml is not None and self.slot:
            try:
                self.game = self._game_from_yaml()
            except (ConfigError, OSError, yaml.YAMLError):
                pass  # reported by connection_problems()

    def connection_problems(self) -> list[str]:
        """What is missing before this config can connect; empty when ready."""
        problems = []
        if not self.server and not self.room_url:
            problems.append("Set a room link or a server address")
        if not self.slot:
            problems.append("Choose the slot to stand in for")
        if not self.game:
            problems.append("Set the slot's game (or pick a player file or room that names it)")
        return problems

    def setup_values(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in SETUP_FIELDS}

    def _game_from_yaml(self) -> str | None:
        if self.player_yaml is None:
            return None
        with open(self.player_yaml, encoding="utf-8-sig") as f:
            docs = [d for d in yaml.safe_load_all(f) if d]
        mine = [d for d in docs if d.get("name") == self.slot] or docs
        if len(mine) != 1:
            raise ConfigError(f"{self.player_yaml}: expected exactly one player document for {self.slot!r}")
        game = mine[0].get("game")
        if isinstance(game, str):
            return game
        if isinstance(game, dict):
            weighted = [g for g, w in game.items() if w]
            if len(weighted) == 1:
                return weighted[0]
        raise ConfigError(f"{self.player_yaml}: `game` is weighted/random; set `game` explicitly")


_BOOL_TRUE = {"1", "true", "yes", "on"}
_BOOL_FALSE = {"0", "false", "no", "off"}


def _coerce(name: str, raw: str, current: Any) -> Any:
    ftype = {f.name: f.type for f in dataclasses.fields(Config)}[name]
    if "bool" in str(ftype):
        low = raw.strip().lower()
        if low in _BOOL_TRUE:
            return True
        if low in _BOOL_FALSE:
            return False
        raise ConfigError(f"STANDIN_{name.upper()}: not a boolean: {raw!r}")
    if "list" in str(ftype):
        return [p for p in raw.split(os.pathsep) if p]
    if str(ftype) == "int":
        try:
            return int(raw)
        except ValueError:
            raise ConfigError(f"STANDIN_{name.upper()}: not an integer: {raw!r}") from None
    if "dict" in str(ftype):
        value = yaml.safe_load(raw)
        if not isinstance(value, dict):
            raise ConfigError(f"STANDIN_{name.upper()}: expected a YAML/JSON mapping")
        return value
    return raw


def load_config(path: str | os.PathLike | None = None, env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    data: dict[str, Any] = {}
    path = path or env.get("STANDIN_CONFIG")
    if path:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: top level must be a mapping")
    known = {f.name for f in dataclasses.fields(Config)}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown config keys: {', '.join(sorted(unknown))}")
    for name in known:
        key = f"STANDIN_{name.upper()}"
        if key in env:
            data[name] = _coerce(name, env[key], data.get(name))
    return Config(**data)
