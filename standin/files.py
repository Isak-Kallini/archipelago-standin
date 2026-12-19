"""Uploaded files: player YAMLs, apworlds and spoiler logs, kept under ``data_dir/files``.

Every upload is validated before it is stored, and described (which players/games a YAML
holds, which game and version an apworld is, which seed a spoiler belongs to) so the UI can
show what each file is. Note that apworlds are Python code that runs inside this service.
"""
from __future__ import annotations

import io
import json
import re
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

KINDS = ("players", "worlds", "spoilers")
_SUFFIXES = {"players": (".yaml", ".yml"), "worlds": (".apworld",), "spoilers": (".txt",)}
MAX_BYTES = {"players": 2 * 1024 * 1024, "worlds": 64 * 1024 * 1024, "spoilers": 64 * 1024 * 1024}
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.()+-]{0,120}$")


class FileError(ValueError):
    pass


@dataclass
class StoredFile:
    kind: str
    name: str
    size: int
    modified: float
    info: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "name": self.name, "size": self.size, "modified": self.modified, **self.info}


class FileStore:
    def __init__(self, data_dir: Path):
        self.root = Path(data_dir) / "files"
        for kind in KINDS:
            (self.root / kind).mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths

    def _check_kind(self, kind: str) -> None:
        if kind not in KINDS:
            raise FileError(f"unknown file kind {kind!r}")

    def _check_name(self, kind: str, name: str) -> None:
        if Path(name).name != name or not _NAME_RE.match(name):
            raise FileError("file names may only use letters, digits, spaces and _ . ( ) + -")
        if not name.lower().endswith(_SUFFIXES[kind]):
            raise FileError(f"{kind} files must end in {' or '.join(_SUFFIXES[kind])}")

    def path(self, kind: str, name: str) -> Path:
        self._check_kind(kind)
        self._check_name(kind, name)
        p = self.root / kind / name
        if not p.is_file():
            raise FileError(f"no such file: {name}")
        return p

    def exists(self, kind: str, name: str) -> bool:
        try:
            self.path(kind, name)
            return True
        except FileError:
            return False

    # ------------------------------------------------------------------ operations

    def list(self, kind: str) -> list[StoredFile]:
        self._check_kind(kind)
        out = []
        for p in sorted((self.root / kind).iterdir(), key=lambda p: p.name.lower()):
            if not p.is_file() or p.name.startswith("."):
                continue
            try:
                info = describe(kind, p.name, p.read_bytes())
            except FileError as e:
                info = {"error": str(e)}
            st = p.stat()
            out.append(StoredFile(kind, p.name, st.st_size, st.st_mtime, info))
        return out

    def save(self, kind: str, name: str, data: bytes) -> StoredFile:
        self._check_kind(kind)
        self._check_name(kind, name)
        if len(data) > MAX_BYTES[kind]:
            raise FileError(f"file is too large (limit {MAX_BYTES[kind] // (1024 * 1024)} MB)")
        info = describe(kind, name, data)
        dest = self.root / kind / name
        tmp = dest.with_name(f".{name}.upload")
        tmp.write_bytes(data)
        tmp.replace(dest)
        return StoredFile(kind, name, len(data), time.time(), info)

    def delete(self, kind: str, name: str) -> None:
        self.path(kind, name).unlink()

    def import_file(self, kind: str, source: Path) -> str:
        """Copy an existing file (e.g. named in config.yaml) into the store; returns its name."""
        name = source.name
        self.save(kind, name, source.read_bytes())
        return name


# ---------------------------------------------------------------------------- validation

def describe(kind: str, name: str, data: bytes) -> dict[str, Any]:
    if kind == "players":
        return _describe_player_yaml(data)
    if kind == "worlds":
        return _describe_apworld(name, data)
    return _describe_spoiler(data)


def _text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise FileError("file is not UTF-8 text") from None


def _describe_player_yaml(data: bytes) -> dict[str, Any]:
    try:
        docs = [d for d in yaml.safe_load_all(_text(data)) if d is not None]
    except yaml.YAMLError as e:
        raise FileError(f"not valid YAML: {e}") from None
    players = []
    for d in docs:
        if not isinstance(d, dict) or "name" not in d or "game" not in d:
            raise FileError("every document needs a `name` and a `game`")
        game = d["game"]
        games = [game] if isinstance(game, str) else [g for g, w in game.items() if w] if isinstance(game, dict) else []
        players.append({"name": str(d["name"]), "games": games})
    if not players:
        raise FileError("no player found in this file")
    return {"players": players}


def _describe_apworld(name: str, data: bytes) -> dict[str, Any]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise FileError("an .apworld must be a zip file") from None
    stem = name.rsplit(".", 1)[0]
    names = zf.namelist()
    if f"{stem}/__init__.py" not in names and f"{stem}/__init__.pyc" not in names:
        tops = sorted({n.split("/", 1)[0] for n in names if "/" in n})
        raise FileError(f"{name} must contain a folder named {stem!r} with an __init__.py "
                        f"(found: {', '.join(tops) or 'nothing'}); keep the file's original name")
    manifest: dict[str, Any] = {}
    for candidate in (f"{stem}/archipelago.json", "archipelago.json"):
        if candidate in names:
            try:
                manifest = json.loads(zf.read(candidate).decode("utf-8-sig"))
            except (ValueError, UnicodeDecodeError):
                raise FileError("archipelago.json in this apworld is not valid JSON") from None
            break
    return {"game": manifest.get("game"), "world_version": manifest.get("world_version"),
            "minimum_ap_version": manifest.get("minimum_ap_version")}


_SPOILER_HEAD = re.compile(r"^Archipelago Version (?P<version>\S+)\s+-\s+Seed: (?P<seed>\S+)")


def _describe_spoiler(data: bytes) -> dict[str, Any]:
    text = _text(data)
    first = text.lstrip().splitlines()[0] if text.strip() else ""
    m = _SPOILER_HEAD.match(first)
    if not m:
        raise FileError("this does not look like an Archipelago spoiler log")
    players = re.findall(r"^Player \d+: (.+)$", text[:200_000], flags=re.M)
    return {"ap_version": m["version"], "seed": m["seed"], "players": players}
