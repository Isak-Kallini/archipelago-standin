"""Locate and import the pinned Archipelago checkout.

Archipelago is not a pip package, so the service runs against a source checkout
(a git tag) whose location is given by ``AP_PATH`` (or the config). Everything
that touches AP modules should import them through here so that the path is set
up exactly once and AP's interactive dependency updater is disabled.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_DEFAULT_AP_PATH = Path(__file__).resolve().parent.parent / "vendor" / "Archipelago"
_ap_path: Path | None = None


def ap_path() -> Path:
    if _ap_path is None:
        raise RuntimeError("Archipelago not initialised; call standin.apenv.init() first")
    return _ap_path


def init(path: str | os.PathLike | None = None, user_dir: str | os.PathLike | None = None) -> Path:
    """Put the AP checkout on sys.path. Idempotent; the first call wins.

    ``user_dir`` replaces AP's writable "user path" (custom_worlds, logs, host.yaml) so the
    checkout itself can stay read-only, e.g. inside a container image.
    """
    global _ap_path
    if _ap_path is not None:
        return _ap_path
    resolved = Path(path or os.environ.get("AP_PATH") or _DEFAULT_AP_PATH).resolve()
    if not (resolved / "NetUtils.py").is_file() or not (resolved / "MultiServer.py").is_file():
        raise RuntimeError(f"{resolved} does not look like an Archipelago source checkout")
    # AP's ModuleUpdate otherwise blocks on input() asking to install GUI requirements.
    os.environ.setdefault("SKIP_REQUIREMENTS_UPDATE", "1")
    if str(resolved) not in sys.path:
        sys.path.insert(0, str(resolved))
    if user_dir is not None:
        user = Path(user_dir).resolve()
        user.mkdir(parents=True, exist_ok=True)
        import Utils  # type: ignore[import-not-found]
        Utils.user_path.cached_path = str(user)
    # Never let AP rewrite its host.yaml at exit (it also asserts when run under pytest).
    import settings as ap_settings  # type: ignore[import-not-found]
    ap_settings.skip_autosave = True
    _ap_path = resolved
    return resolved


def ap_version() -> tuple[int, int, int]:
    init()
    import Utils  # type: ignore[import-not-found]
    return tuple(Utils.version_tuple)  # type: ignore[return-value]
