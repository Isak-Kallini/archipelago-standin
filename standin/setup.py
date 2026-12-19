"""The slot setup edited in the web UI: where to connect, as whom, and which files to use.

Saved in the service's database. Files are referenced by name in the upload store
(``files.FileStore``). On first start, setup values from config.yaml / the environment seed it
(files they point at are copied into the store); after that the saved setup wins.
"""
from __future__ import annotations

import dataclasses
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from .config import Config, ConfigError
from .files import FileError, FileStore
from .room import RoomError, parse_room_url
from .store import Store

log = logging.getLogger(__name__)

_SERVER_RE = re.compile(r"^(?:wss?://)?[A-Za-z0-9.-]+(?::\d{1,5})?/?$")


class SetupError(ValueError):
    pass


@dataclass
class Setup:
    room_url: str | None = None
    server: str | None = None
    slot: str | None = None
    game: str | None = None
    password: str | None = None
    player_file: str | None = None
    apworlds: list[str] = field(default_factory=list)
    spoiler_file: str | None = None
    option_overrides: dict[str, Any] = field(default_factory=dict)

    def target(self) -> tuple[Any, ...]:
        """What identifies the multiworld slot we act for."""
        return (self.room_url, self.server, self.slot)

    def public(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["password_set"] = bool(d.pop("password"))
        return d


class SetupManager:
    KEY = "setup"

    def __init__(self, store: Store, files: FileStore, base: Config):
        self.store = store
        self.files = files
        self.base = base
        saved = store.get_setting(self.KEY)
        if saved is None:
            self.setup = self._seed_from_config()
            self._save()
        else:
            self.setup = Setup(**saved)
            if any(getattr(base, f) for f in ("slot", "server", "room_url", "player_yaml")) and \
                    (base.slot, base.room_url, base.server) != (self.setup.slot, self.setup.room_url,
                                                                 self.setup.server):
                log.warning("slot settings in config.yaml/environment differ from the setup saved in the "
                            "web UI; the saved setup is used")

    # ------------------------------------------------------------------ persistence

    def _save(self) -> None:
        self.store.set_setting(self.KEY, dataclasses.asdict(self.setup))

    def _seed_from_config(self) -> Setup:
        b = self.base
        setup = Setup(room_url=b.room_url, server=b.server, slot=b.slot, game=b.game, password=b.password,
                      option_overrides=dict(b.option_overrides))
        try:
            if b.player_yaml:
                setup.player_file = self.files.import_file("players", b.player_yaml)
            setup.apworlds = [self.files.import_file("worlds", p) for p in b.apworlds]
            if b.spoiler:
                setup.spoiler_file = self.files.import_file("spoilers", b.spoiler)
        except (OSError, FileError) as e:
            log.warning("could not copy a file named in config.yaml into the data folder: %s", e)
        return setup

    # ------------------------------------------------------------------ editing

    def update(self, changes: dict[str, Any]) -> tuple[Setup, Setup]:
        """Validate and save; returns (old, new)."""
        known = {f.name for f in dataclasses.fields(Setup)}
        unknown = set(changes) - known
        if unknown:
            raise SetupError(f"unknown setup fields: {', '.join(sorted(unknown))}")
        old = self.setup
        values = dataclasses.asdict(old)
        for name, value in changes.items():
            if name == "password" and value is None:
                continue  # None = keep; "" = clear
            values[name] = value
        new = Setup(**values)
        self._validate(new)
        self.setup = new
        self._save()
        return old, new

    def _validate(self, s: Setup) -> None:
        for name in ("room_url", "server", "slot", "game", "password", "player_file", "spoiler_file"):
            value = getattr(s, name)
            if value is not None and not isinstance(value, str):
                raise SetupError(f"{name} must be text")
            if isinstance(value, str):
                value = value.strip()
                setattr(s, name, value or None)
        if s.room_url:
            try:
                parse_room_url(s.room_url)
            except RoomError as e:
                raise SetupError(f"Room link: {e}") from None
            s.server = None
        if s.server and not _SERVER_RE.match(s.server):
            raise SetupError("Server must look like host:port, e.g. archipelago.gg:38281")
        if not isinstance(s.apworlds, list) or not all(isinstance(n, str) for n in s.apworlds):
            raise SetupError("apworlds must be a list of file names")
        s.apworlds = list(dict.fromkeys(s.apworlds))
        for kind, names in (("players", [s.player_file]), ("worlds", s.apworlds), ("spoilers", [s.spoiler_file])):
            for name in names:
                if name and not self.files.exists(kind, name):
                    raise SetupError(f"{name} has not been uploaded")
        if isinstance(s.option_overrides, str):
            try:
                s.option_overrides = yaml.safe_load(s.option_overrides) or {}
            except yaml.YAMLError as e:
                raise SetupError(f"Option overrides are not valid YAML: {e}") from None
        if not isinstance(s.option_overrides, dict):
            raise SetupError("Option overrides must be a mapping of option name to value")

    def uses(self, kind: str, name: str) -> bool:
        s = self.setup
        return {"players": [s.player_file], "worlds": s.apworlds, "spoilers": [s.spoiler_file]}[kind].count(name) > 0

    # ------------------------------------------------------------------ effective config

    def config(self) -> Config:
        """The startup config with this setup applied."""
        s = self.setup
        try:
            return dataclasses.replace(
                self.base, room_url=s.room_url, server=s.server if not s.room_url else None, slot=s.slot,
                game=s.game, password=s.password,
                player_yaml=self.files.path("players", s.player_file) if s.player_file else None,
                apworlds=[self.files.path("worlds", n) for n in s.apworlds],
                spoiler=self.files.path("spoilers", s.spoiler_file) if s.spoiler_file else None,
                option_overrides=dict(s.option_overrides))
        except (FileError, ConfigError) as e:
            raise SetupError(str(e)) from None
