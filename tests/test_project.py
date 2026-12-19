"""Checks on the repository itself: things that must be changed together stay together."""
from __future__ import annotations

import re
from pathlib import Path

from standin import apenv
from standin.client import _ALLOWED_CMDS

ROOT = Path(__file__).resolve().parent.parent


def _pins(path: Path) -> dict[str, str]:
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Za-z0-9_.-]+)==(\S+)", line.strip())
        if m:
            pins[m[1].lower()] = m[2]
    return pins


def test_ap_version_is_the_same_everywhere() -> None:
    """The submodule, the Docker image and requirements-ap.txt must name one AP release
    (see "Version matching" in AGENTS.md)."""
    submodule = ".".join(map(str, apenv.ap_version()))
    dockerfile = re.search(r"^ARG AP_VERSION=(\S+)$", (ROOT / "Dockerfile").read_text(), re.M)
    req_ap = re.search(r"Archipelago (\d+\.\d+\.\d+)", (ROOT / "requirements-ap.txt").read_text())
    assert dockerfile and req_ap
    assert (dockerfile[1], req_ap[1]) == (submodule, submodule)


def test_shared_requirements_agree() -> None:
    """Both lists go into one environment, so a package pinned in both needs one version."""
    service, ap = _pins(ROOT / "requirements.txt"), _pins(ROOT / "requirements-ap.txt")
    clashes = {name: (service[name], ap[name]) for name in service.keys() & ap.keys() if service[name] != ap[name]}
    assert not clashes


def test_client_command_allowlist_is_unchanged() -> None:
    """Widening this is a safety decision for the owner, not a refactor (see AGENTS.md)."""
    assert _ALLOWED_CMDS == {"Connect", "GetDataPackage", "LocationScouts", "LocationChecks", "Sync"}
