"""Rebuild the stand-in slot's world from Archipelago's own world code and evaluate logic.

No game-specific logic lives here. We build a one-player MultiWorld of the slot's game
and run generation up to (not including) fill, the same idea Universal Tracker uses:

* **slot_data mode** (preferred): worlds that implement ``interpret_slot_data`` and/or
  ``ut_can_gen_without_yaml`` (TUNIC among them) rebuild themselves from the slot_data
  the server hands us, via ``multiworld.re_gen_passthrough[game]``. This reproduces
  things options alone cannot (TUNIC entrance pairings, ability page order, ...).
* **yaml mode** (fallback): roll the player's YAML; options that were random in the YAML
  must be supplied by the user (e.g. parsed from the spoiler log), otherwise the
  result is flagged as approximate.

The rebuilt world's location ids are checked against the server's list for the slot.

Spheres: sphere 0 = missing locations reachable with what the slot has received.
Sphere n+1 = what becomes reachable after also collecting the items in spheres <= n
that go to this slot. Items for other players never feed back.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import inspect
import logging
import sys
import threading
import types
import time
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import apenv
from .state import Item, ItemFlags

log = logging.getLogger(__name__)

_worlds_lock = threading.Lock()
_worlds_loaded = False
GEN_STEPS = ("generate_early", "create_regions", "create_items", "set_rules", "connect_entrances", "generate_basic")


class LogicBuildError(RuntimeError):
    """The world could not be rebuilt, or does not match the server."""

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.details = details or {}


# ---------------------------------------------------------------------------- world loading

_quiet_lock = threading.Lock()
_quiet_levels: list[int] = []        # levels asked for by the quiet blocks active right now
_quiet_saved: tuple[int, int] = (logging.NOTSET, logging.NOTSET)


@contextlib.contextmanager
def _quiet_logging(level: int = logging.CRITICAL) -> Iterator[None]:
    """Hide AP's chatty logging (it logs through the root logger) while generating.

    Raises the root logger's level, which is process-wide, so it is reference-counted:
    blocks can overlap across threads (a build and an apworld load) without leaving the
    root level stuck. The ``standin`` logger is pinned to the old level meanwhile, so the
    service's own messages (e.g. sends) are not hidden.
    """
    global _quiet_saved
    root = logging.getLogger()
    ours = logging.getLogger("standin")
    with _quiet_lock:
        if not _quiet_levels:
            _quiet_saved = (root.level, ours.level)
            if ours.level == logging.NOTSET:
                ours.setLevel(root.getEffectiveLevel())
        _quiet_levels.append(level)
        root.setLevel(min(_quiet_levels))
    try:
        yield
    finally:
        with _quiet_lock:
            _quiet_levels.remove(level)
            if _quiet_levels:
                root.setLevel(min(_quiet_levels))
            else:
                root.setLevel(_quiet_saved[0])
                ours.setLevel(_quiet_saved[1])


@dataclass
class ApworldLoad:
    """What happened to one uploaded .apworld."""
    name: str
    sha: str
    status: str            # loaded | builtin | superseded | failed
    game: str | None = None
    message: str = ""


_apworld_loads: dict[str, ApworldLoad] = {}   # by content hash


def _import_worlds() -> None:
    global _worlds_loaded
    if not _worlds_loaded:
        with _quiet_logging():
            __import__("worlds")  # registers every built-in world (slow part, ~1s)
        _worlds_loaded = True


def load_worlds(apworlds: Iterable[Path] = ()) -> dict[str, str]:
    """Import AP's worlds once, then load each given .apworld that is not loaded yet.

    Apworlds are loaded from a private copy (keyed by content hash) so a file replaced on
    disk never changes code that is already imported. A game can only be registered once
    per process: an apworld for a game that is built in, or already loaded from another
    file, is reported (see ``apworld_loads``) and not used; switching versions of a loaded
    apworld needs a restart. Returns AP's ``failed_world_loads``.
    """
    apenv.init()
    with _worlds_lock:
        _import_worlds()
        for src in apworlds:
            _load_apworld(Path(src))
        import worlds  # type: ignore[import-not-found]
        for name, reason in worlds.failed_world_loads.items():
            log.debug("world %s failed to load: %s", name, reason.strip().splitlines()[-1:])
        return dict(worlds.failed_world_loads)


def apworld_load(path: Path) -> ApworldLoad | None:
    """The load result for this file's current contents, if it was loaded in this process."""
    try:
        return _apworld_loads.get(hashlib.sha256(Path(path).read_bytes()).hexdigest())
    except OSError:
        return None


def installed_games() -> list[str]:
    """Games this process can rebuild: built-in worlds plus apworlds loaded so far."""
    apenv.init()
    with _worlds_lock:
        _import_worlds()
    from worlds.AutoWorld import AutoWorldRegister  # type: ignore[import-not-found]
    return sorted(g for g in AutoWorldRegister.world_types if g != "Archipelago")


def _load_apworld(src: Path) -> ApworldLoad:
    if src.suffix != ".apworld" or not src.is_file():
        raise LogicBuildError(f"not an .apworld file: {src}")
    data = src.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if sha in _apworld_loads:
        return _apworld_loads[sha]
    import Utils  # type: ignore[import-not-found]
    import worlds  # type: ignore[import-not-found]
    from worlds.AutoWorld import AutoWorldRegister  # type: ignore[import-not-found]
    from worlds.Files import APWorldContainer, InvalidDataError  # type: ignore[import-not-found]

    copy = Path(Utils.user_path("standin_apworlds")) / sha[:16] / src.name
    copy.parent.mkdir(parents=True, exist_ok=True)
    if not copy.exists():
        copy.write_bytes(data)
    module = f"worlds.{copy.stem}"
    result = ApworldLoad(src.name, sha, "failed")
    _apworld_loads[sha] = result
    container = APWorldContainer(str(copy))
    try:
        container.read()
    except InvalidDataError as e:
        log.warning("%s has no valid manifest (%s); loading anyway", src.name, e)
    except Exception as e:  # BadZipFile and friends
        result.message = f"not a valid apworld: {e}"
        return result
    result.game = container.game
    version = tuple(Utils.version_tuple)
    if container.minimum_ap_version and container.minimum_ap_version > version:
        result.message = (f"needs Archipelago {'.'.join(map(str, container.minimum_ap_version))} or newer; "
                          f"this service runs {'.'.join(map(str, version))}")
        return result
    if container.maximum_ap_version and container.maximum_ap_version < version:
        result.message = (f"supports Archipelago up to {'.'.join(map(str, container.maximum_ap_version))}; "
                          f"this service runs {'.'.join(map(str, version))}")
        return result
    if container.game and container.game in AutoWorldRegister.world_types:
        return _already_registered(result, container.game)
    if module in sys.modules:
        owner = getattr(sys.modules[module], "__file__", "") or ""
        result.status = "superseded"
        result.message = (f"another {src.name} is already loaded; restart the service to use this one"
                          if "standin_apworlds" in owner else
                          f"a built-in world already uses the name {copy.stem!r}")
        return result
    source = worlds.WorldSource(str(copy), is_zip=True, relative=False)
    worlds.add_apworld_spec(source, container)
    before = set(AutoWorldRegister.world_types)
    with _quiet_logging():
        ok = source.load()
    added = [g for g in AutoWorldRegister.world_types if g not in before]
    if not ok or not added:
        reason = worlds.failed_world_loads.get(copy.stem, "")
        last = reason.strip().splitlines()[-1] if reason.strip() else "it registered no game"
        result.message = f"could not be loaded: {last}"
        return result
    result.game = added[0]
    result.status = "loaded"
    cls = AutoWorldRegister.world_types[result.game]
    if container.world_version:
        cls.world_version = container.world_version
    with contextlib.suppress(Exception):
        import zipfile
        with zipfile.ZipFile(copy) as zf:
            manifest = container.read_contents(zf)
        manifest.pop("version", None)
        manifest.pop("compatible_version", None)
        cls.manifest = manifest
    log.info("loaded %s (%s)", src.name, result.game)
    return result


def _already_registered(result: ApworldLoad, game: str) -> ApworldLoad:
    from worlds.AutoWorld import AutoWorldRegister  # type: ignore[import-not-found]
    owner = getattr(sys.modules.get(AutoWorldRegister.world_types[game].__module__), "__file__", "") or ""
    if "standin_apworlds" in owner:
        result.status = "superseded"
        result.message = f"another apworld for {game} is already loaded; restart the service to use this one"
    else:
        result.status = "builtin"
        result.message = f"{game} is built into this Archipelago version; that version is used instead"
    return result


def world_class(game: str) -> Any:
    from worlds.AutoWorld import AutoWorldRegister  # type: ignore[import-not-found]
    try:
        return AutoWorldRegister.world_types[game]
    except KeyError:
        import worlds  # type: ignore[import-not-found]
        hint = [n for n in worlds.failed_world_loads if n.lower() in game.lower().replace(" ", "")]
        raise LogicBuildError(f"no world installed for game {game!r}"
                              + (f" (world {hint[0]!r} failed to load)" if hint else "")
                              + "; add its .apworld to `apworlds`") from None


# ---------------------------------------------------------------------------- options

def _is_random(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower().startswith("random")
    if isinstance(value, dict):
        weighted = [k for k, w in value.items() if w]
        return len(weighted) > 1 or any(_is_random(k) for k in weighted)
    return False


def _player_weights(player_yaml: Path | None, slot_name: str, game: str) -> dict[str, Any]:
    if player_yaml is None:
        return {"name": slot_name, "game": game, game: {}}
    with open(player_yaml, encoding="utf-8-sig") as f:
        docs = [d for d in yaml.safe_load_all(f) if d]
    matches = [d for d in docs if d.get("name") == slot_name] or \
              [d for d in docs if d.get("game") == game or (isinstance(d.get("game"), dict) and game in d["game"])]
    if len(matches) != 1:
        raise LogicBuildError(f"{player_yaml}: expected one player document for {slot_name!r}, found {len(matches)}")
    weights = dict(matches[0])
    weights["game"] = game  # the game is known from the server, never re-roll it
    weights["name"] = slot_name
    weights.setdefault(game, {})
    return weights


def random_options_in_yaml(weights: Mapping[str, Any], game: str) -> list[str]:
    cls = world_class(game)
    section = weights.get(game) or {}
    out = []
    for key in cls.options_dataclass.type_hints:
        if key in section and _is_random(section[key]):
            out.append(key)
        elif key in weights and key not in section and _is_random(weights[key]):
            out.append(key)
    return out


def parse_spoiler_options(spoiler_text: str, slot_name: str, game: str) -> dict[str, str]:
    """Option values for one player from a spoiler log header, keyed by option key.

    Values are the spoiler's display strings (e.g. ``Yes``, ``Normal``, ``20``); feed them
    to ``build_logic(option_overrides=...)``, which parses them with ``Option.from_any``.
    """
    cls = world_class(game)
    by_display: dict[str, str] = {}
    for key, opt in cls.options_dataclass.type_hints.items():
        by_display.setdefault(getattr(opt, "display_name", key), key)
    names = sorted(by_display, key=len, reverse=True)
    lines = spoiler_text.lstrip("﻿").splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if ln.startswith("Player ") and ln.split(": ", 1)[-1] == slot_name)
    except StopIteration:
        raise LogicBuildError(f"player {slot_name!r} not found in spoiler") from None
    result: dict[str, str] = {}
    for line in lines[start + 1:]:
        if not line.strip():
            break
        for display in names:
            if line.startswith(display + ":"):
                value = line[len(display) + 1:].strip()
                if value:
                    result[by_display[display]] = value
                break
    return result


def _roll_options(weights: dict[str, Any], game: str, overrides: Mapping[str, Any]) -> argparse.Namespace:
    import Generate  # type: ignore[import-not-found]
    from BaseClasses import PlandoOptions  # type: ignore[import-not-found]
    plando = PlandoOptions.from_option_string("bosses, items, connections, texts")
    try:
        with _quiet_logging(logging.ERROR):
            ns = Generate.roll_settings(weights, plando)
    except Exception as e:
        raise LogicBuildError(f"could not roll the player's options: {e}") from e
    cls = world_class(game)
    hints = cls.options_dataclass.type_hints
    for key, raw in overrides.items():
        if key not in hints:
            raise LogicBuildError(f"unknown option {key!r} for {game}")
        try:
            option = hints[key].from_any(raw)
            if hasattr(option, "verify"):
                option.verify(cls, weights["name"], plando)
        except Exception as e:
            raise LogicBuildError(f"invalid value {raw!r} for option {key!r}: {e}") from e
        setattr(ns, key, option)
    return ns


# ---------------------------------------------------------------------------- UT compatibility

# Universal Tracker version we present to worlds during slot_data regeneration when the real
# UT apworld is not installed. Worlds written for UT's regen hooks sometimes check that UT is
# new enough (e.g. EldenRing: ``from worlds.tracker import UT_VERSION_TUPLE``) for UT's map
# features; the logic side of the contract is only re_gen_passthrough/generation_is_fake.
UT_COMPAT_VERSION = "v0.3.9"


class _UTVersionShim(types.ModuleType):
    """A stand-in ``worlds.tracker`` exposing only UT's version constants."""

    def __init__(self) -> None:
        super().__init__("worlds.tracker", "stand-in for Universal Tracker's version constants")
        from Utils import tuplize_version  # type: ignore[import-not-found]
        self.UT_VERSION = UT_COMPAT_VERSION
        self.UT_VERSION_TUPLE = tuplize_version(UT_COMPAT_VERSION[1:])
        self.__path__: list[str] = []  # a package, so `import worlds.tracker.X` fails cleanly
        self.accessed = False

    def __getattribute__(self, name: str) -> Any:
        if name in ("UT_VERSION", "UT_VERSION_TUPLE"):
            object.__setattr__(self, "accessed", True)
        return super().__getattribute__(name)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        raise LogicBuildError(f"this world needs Universal Tracker's {name!r} to rebuild; only UT's version "
                              "constants are provided. Install the Universal Tracker apworld via `apworlds` "
                              "if this world cannot work without it")


@contextlib.contextmanager
def _ut_version_shim() -> Iterator[_UTVersionShim | None]:
    """Provide worlds.tracker for the duration of a build unless the real UT is installed."""
    import importlib.util
    if "worlds.tracker" in sys.modules or importlib.util.find_spec("worlds.tracker") is not None:
        yield None
        return
    shim = _UTVersionShim()
    sys.modules["worlds.tracker"] = shim
    try:
        yield shim
    finally:
        if sys.modules.get("worlds.tracker") is shim:
            del sys.modules["worlds.tracker"]


# ---------------------------------------------------------------------------- build

@dataclass
class BuildReport:
    game: str
    mode: str                         # "slot_data" or "yaml"
    exact: bool                       # False: logic may differ from the real seed
    warnings: list[str] = field(default_factory=list)
    unresolved_random_options: list[str] = field(default_factory=list)
    extra_locations: list[int] = field(default_factory=list)   # in our world, not on the server
    notes: list[str] = field(default_factory=list)            # informational, not accuracy-related
    seconds: float = 0.0


def _slot_data_hook(cls: Any) -> tuple[str, Any]:
    """('static', fn) for a regen-style hook, ('instance', None) for one that needs a world,
    ('none', None) otherwise."""
    attr = inspect.getattr_static(cls, "interpret_slot_data", None)
    if isinstance(attr, (staticmethod, classmethod)):
        return "static", getattr(cls, "interpret_slot_data")
    if attr is not None:
        return "instance", None
    return "none", None


def build_logic(*, game: str, slot_name: str, slot_data: Mapping[str, Any] | None,
                server_locations: Collection[int], player_yaml: Path | None = None,
                option_overrides: Mapping[str, Any] | None = None, seed: int | None = None,
                apworlds: Iterable[Path] = ()) -> LogicWorld:
    """Rebuild the slot's world and check it against the server's location list."""
    started = time.perf_counter()
    load_worlds(apworlds)
    from BaseClasses import CollectionState, MultiWorld  # type: ignore[import-not-found]
    from worlds import AutoWorld  # type: ignore[import-not-found]
    from worlds.generic.Rules import exclusion_rules  # type: ignore[import-not-found]

    cls = world_class(game)
    report = BuildReport(game=game, mode="yaml", exact=True)
    if getattr(cls, "disable_ut", False):
        report.exact = False
        report.warnings.append(f"the {game} world author has asked trackers not to rebuild this world; "
                               "logic is likely wrong")

    hook_kind, hook = _slot_data_hook(cls)
    passthrough: Any = None
    if slot_data is not None and hook_kind == "static":
        passthrough = hook(dict(slot_data))
        if passthrough is None and getattr(cls, "ut_can_gen_without_yaml", False):
            passthrough = dict(slot_data)
    elif slot_data is not None and getattr(cls, "ut_can_gen_without_yaml", False):
        passthrough = dict(slot_data)
    if passthrough is not None:
        report.mode = "slot_data"

    weights = _player_weights(player_yaml, slot_name, game)
    overrides = dict(option_overrides or {})
    if report.mode == "yaml":
        if player_yaml is None:
            report.exact = False
            report.warnings.append(f"{game} cannot rebuild from slot_data and no player YAML was given; "
                                   "using default options")
        unresolved = [k for k in random_options_in_yaml(weights, game) if k not in overrides]
        if unresolved:
            report.exact = False
            report.unresolved_random_options = unresolved
            report.warnings.append("options that were random in the YAML have no rolled value: "
                                   + ", ".join(unresolved))
        if hook_kind == "none":
            report.warnings.append(f"{game} has no slot_data support; anything it randomises outside its "
                                   "options (not checkable here) will make logic approximate")
        elif slot_data is None:
            report.exact = False
            report.warnings.append(f"{game} normally rebuilds from the server's slot_data (e.g. randomised "
                                   "entrances); without it the rebuilt logic is approximate")

    ns = _roll_options(weights, game, overrides)

    mw = MultiWorld(1)
    mw.generation_is_fake = True
    mw.enforce_deferred_connections = "off"   # absent player: we want the full entrance layout
    if passthrough is not None:
        mw.re_gen_passthrough = {game: passthrough}
    mw.set_seed(seed)
    mw.game = {1: game}
    mw.player_name = {1: slot_name}
    from BaseClasses import PlandoOptions  # type: ignore[import-not-found]
    mw.plando_options = PlandoOptions.from_option_string("bosses, items, connections, texts")
    args = argparse.Namespace(**{k: {1: v} for k, v in vars(ns).items()})
    shim_ctx = _ut_version_shim() if passthrough is not None else contextlib.nullcontext()
    try:
        with _quiet_logging(logging.ERROR), shim_ctx as shim:
            mw.set_options(args)
            mw.state = CollectionState(mw)
            for step in GEN_STEPS:
                AutoWorld.call_all(mw, step)
                if step == "set_rules":
                    exclusion_rules(mw, 1, mw.worlds[1].options.exclude_locations.value)
            if hook_kind == "instance" and slot_data is not None:
                mw.worlds[1].interpret_slot_data(dict(slot_data))
        if shim is not None and shim.accessed:
            report.notes.append(f"{game} checked for Universal Tracker; it was given UT's version "
                                f"({UT_COMPAT_VERSION}) without UT itself")
    except LogicBuildError:
        raise
    except Exception as e:
        raise LogicBuildError(f"{game} world failed to generate ({report.mode} mode): {type(e).__name__}: {e}") from e

    # The server sends the starting inventory as ReceivedItems; drop generation's copies.
    mw.precollected_items[1] = [i for i in mw.precollected_items[1] if i.code is None]

    world = LogicWorld(mw, report)
    server = set(server_locations)
    ours = set(world.location_by_id)
    missing_here = sorted(server - ours)
    if missing_here:
        names = mw.worlds[1].location_id_to_name
        raise LogicBuildError(
            f"rebuilt {game} world lacks {len(missing_here)} of the server's locations; the options, "
            "apworld version or slot_data handling do not match the real seed",
            {"missing_in_rebuild": [names.get(i, str(i)) for i in missing_here[:50]], "report": report})
    report.extra_locations = sorted(ours - server)
    if report.extra_locations:
        report.warnings.append(f"rebuilt world has {len(report.extra_locations)} locations the server does not "
                               "list; they are ignored")
    report.seconds = time.perf_counter() - started
    log.info("rebuilt %s world in %.2fs (%s mode, exact=%s)", game, report.seconds, report.mode, report.exact)
    return world


# ---------------------------------------------------------------------------- evaluation

@dataclass
class Evaluation:
    sphere: dict[int, int]            # reachable missing location -> sphere (0 = in logic now)
    unreachable: set[int]             # missing locations not reachable even after simulation
    receivers: frozenset[int]         # slots whose items count as ours (us + our item-link groups)

    @property
    def in_logic(self) -> set[int]:
        return {loc for loc, s in self.sphere.items() if s == 0}

    @property
    def max_sphere(self) -> int:
        return max(self.sphere.values(), default=-1)

    def up_to_sphere(self, n: int) -> list[int]:
        """Locations in spheres 0..n, in sphere order (the plan for 'send sphere n')."""
        return sorted((loc for loc, s in self.sphere.items() if s <= n), key=lambda loc: (self.sphere[loc], loc))


class LogicWorld:
    """A rebuilt one-player world. Not thread-safe: callers serialise access."""

    def __init__(self, multiworld: Any, report: BuildReport):
        self.multiworld = multiworld
        self.world = multiworld.worlds[1]
        self.report = report
        self.location_by_id: dict[int, Any] = {}
        self.event_locations: list[Any] = []
        for loc in multiworld.get_locations(1):
            if isinstance(loc.address, int):
                self.location_by_id[loc.address] = loc
            elif loc.address is None:
                self.event_locations.append(loc)

    def excluded_locations(self) -> frozenset[int]:
        """Locations the world/options mark as excluded (never hold progression)."""
        from BaseClasses import LocationProgressType  # type: ignore[import-not-found]
        return frozenset(loc_id for loc_id, loc in self.location_by_id.items()
                         if loc.progress_type == LocationProgressType.EXCLUDED)

    # -- items

    def _make_item(self, item_id: int, flags: int) -> Any:
        from BaseClasses import ItemClassification  # type: ignore[import-not-found]
        name = self.world.item_id_to_name.get(item_id)
        if name is None:
            raise LogicBuildError(f"item id {item_id} is unknown to the installed {self.report.game} world; "
                                  "the apworld version probably differs from the one the seed was made with")
        item = self.world.create_item(name)
        # Trust the server's classification on top of the world's (as UT does).
        item.classification = item.classification | ItemClassification(flags & 0b111)
        return item

    def base_state(self, received: Iterable[Item]) -> Any:
        from BaseClasses import CollectionState  # type: ignore[import-not-found]
        state = CollectionState(self.multiworld)
        for it in received:
            if it.item > 0:
                state.collect(self._make_item(it.item, it.flags), True)
        self._sweep_events(state)
        return state

    def _sweep_events(self, state: Any) -> None:
        state.sweep_for_advancements(locations=self.event_locations)

    def _collect_ours(self, state: Any, locs: Iterable[int], scouts: Mapping[int, Item],
                      receivers: Collection[int]) -> None:
        changed = False
        for loc in locs:
            s = scouts.get(loc)
            if s is not None and s.player in receivers:
                state.collect(self._make_item(s.item, s.flags), True)
                changed = True
        if changed:
            self._sweep_events(state)

    def _reachable(self, state: Any, locs: Iterable[int]) -> set[int]:
        return {loc for loc in locs if self.location_by_id[loc].can_reach(state)}

    # -- spheres

    def evaluate(self, *, received: Iterable[Item], missing: Collection[int], scouts: Mapping[int, Item],
                 receivers: Collection[int]) -> Evaluation:
        state = self.base_state(received)
        remaining = {loc for loc in missing if loc in self.location_by_id}
        sphere: dict[int, int] = {}
        n = 0
        while remaining:
            reach = self._reachable(state, remaining)
            if not reach:
                break
            for loc in reach:
                sphere[loc] = n
            remaining -= reach
            self._collect_ours(state, reach, scouts, receivers)
            n += 1
        return Evaluation(sphere=sphere, unreachable=remaining, receivers=frozenset(receivers))

    def plan_for_target(self, target: int, evaluation: Evaluation, *, received: Iterable[Item],
                        scouts: Mapping[int, Item]) -> list[int]:
        """Locations to send, in order, so that ``target`` is in logic when it is sent.

        Starts from every earlier-sphere location holding progression for us, then drops
        each one that is not needed (latest sphere first) while the rest stays a valid,
        in-logic sequence. Returns [] if the target is not reachable at all.
        """
        k = evaluation.sphere.get(target)
        if k is None:
            return []
        if k == 0:
            return [target]
        receivers = evaluation.receivers
        candidates = [loc for loc, s in evaluation.sphere.items()
                      if s < k and loc in scouts and scouts[loc].player in receivers
                      and scouts[loc].flags & ItemFlags.PROGRESSION]
        base = self.base_state(received)
        chosen = set(candidates)
        for loc in sorted(candidates, key=lambda c: (-evaluation.sphere[c], c)):
            trial = chosen - {loc}
            if self._feasible(base, trial, target, scouts, receivers) is not None:
                chosen = trial
        order = self._feasible(base, chosen, target, scouts, receivers)
        if order is None:  # should not happen: the full candidate set is what evaluate() used
            raise LogicBuildError("internal error: no feasible plan for a reachable target")
        return order + [target]

    def _feasible(self, base: Any, chosen: Collection[int], target: int, scouts: Mapping[int, Item],
                  receivers: Collection[int]) -> list[int] | None:
        state = base.copy()
        pending = set(chosen)
        order: list[int] = []
        while pending:
            reach = self._reachable(state, pending)
            if not reach:
                return None
            order.extend(sorted(reach))
            pending -= reach
            self._collect_ours(state, reach, scouts, receivers)
        return order if self.location_by_id[target].can_reach(state) else None


def receivers_for(slot: int, players: Mapping[int, Any]) -> frozenset[int]:
    """Our slot plus any item-link group slots we are a member of."""
    groups = {p.slot for p in players.values() if getattr(p, "type", 1) == 2 and slot in p.group_members}
    return frozenset({slot} | groups)
