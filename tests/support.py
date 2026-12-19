"""Test helpers: generate a fixed test multiworld, run a local MultiServer, parse spoilers."""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

from standin import apenv

FIXTURES = Path(__file__).parent / "fixtures"
PLAYERS_DIR = FIXTURES / "players"
TEST_SEED = 424242
ABSENT = "AbsentFox"     # TUNIC, the stand-in slot
BUDDY = "QuestBuddy"     # APQuest
FINDER = "Finder"        # ChecksFinder
PLAYERS = (ABSENT, BUDDY, FINDER)


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["SKIP_REQUIREMENTS_UPDATE"] = "1"
    return env


@dataclass
class Generated:
    multidata: Path
    spoiler: Path


def generate(out_dir: Path, seed: int = TEST_SEED) -> Generated:
    if not sorted(PLAYERS_DIR.glob("*.yaml")):
        raise RuntimeError(f"no player YAMLs in {PLAYERS_DIR}; are they committed?")
    ap = apenv.init()
    out_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [sys.executable, "Generate.py", "--player_files_path", str(PLAYERS_DIR),
         "--outputpath", str(out_dir), "--seed", str(seed), "--spoiler", "3"],
        cwd=ap, env=_env(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600,
    )
    if proc.returncode != 0:
        output = (proc.stdout + proc.stderr).strip().splitlines()
        raise RuntimeError(f"Generate.py exited with {proc.returncode}; last output:\n" + "\n".join(output[-30:]))
    (archive,) = out_dir.glob("AP_*.zip")
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(out_dir)
    (multidata,) = out_dir.glob("AP_*.archipelago")
    (spoiler,) = out_dir.glob("AP_*_Spoiler.txt")
    return Generated(multidata, spoiler)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MultiServer:
    """A local MultiServer subprocess. Keeps its save file between restart() calls."""

    def __init__(self, multidata: Path, workdir: Path, password: str | None = None):
        self.workdir = workdir
        workdir.mkdir(parents=True, exist_ok=True)
        self.multidata = workdir / multidata.name
        shutil.copy(multidata, self.multidata)
        self.password = password
        self.port = free_port()
        self.proc: subprocess.Popen[bytes] | None = None
        self.log_path = workdir / "server.log"

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def start(self) -> None:
        args = [sys.executable, "MultiServer.py", str(self.multidata), "--host", "127.0.0.1",
                "--port", str(self.port), "--loglevel", "info"]
        if self.password:
            args += ["--password", self.password]
        log = open(self.log_path, "ab")
        # stdin stays an open pipe: the server console exits on EOF.
        self.proc = subprocess.Popen(args, cwd=apenv.init(), env=_env(), stdin=subprocess.PIPE,
                                     stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"MultiServer exited early; see {self.log_path}")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("MultiServer did not open its port")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def log(self) -> str:
        return self.log_path.read_text(errors="replace")


def read_multidata(path: Path) -> dict:
    """Decode a .archipelago file (trusted: we generated it)."""
    import pickle
    import zlib
    return pickle.loads(zlib.decompress(path.read_bytes()[1:]))


def spoiler_playthrough(spoiler: Path) -> dict[int, list[tuple[str, str, str, str]]]:
    """sphere -> [(location, owner, item, receiver)] from the Playthrough section."""
    spheres: dict[int, list[tuple[str, str, str, str]]] = {}
    current: int | None = None
    in_section = False
    for line in spoiler.read_text(encoding="utf-8").splitlines():
        if line == "Playthrough:":
            in_section = True
            continue
        if not in_section:
            continue
        head = re.match(r"^(\d+): \{$", line)
        if head:
            current = int(head[1])
            spheres[current] = []
        elif line == "}":
            current = None
        elif current is not None:
            m = _SPOILER_LINE.match(line.strip())
            if m:
                spheres[current].append((m["loc"], m["owner"], m["item"], m["receiver"]))
        elif line and not line[0].isdigit() and spheres:
            break
    return spheres


_SPOILER_LINE = re.compile(r"^(?P<loc>.+) \((?P<owner>[^()]+)\): (?P<item>.+) \((?P<receiver>[^()]+)\)$")


def spoiler_locations(spoiler: Path) -> dict[tuple[str, str], tuple[str, str]]:
    """``(location, owner) -> (item, receiver)`` from the Locations section."""
    result: dict[tuple[str, str], tuple[str, str]] = {}
    in_section = False
    for line in spoiler.read_text(encoding="utf-8").splitlines():
        if line == "Locations:":
            in_section = True
            continue
        if in_section:
            if not line.strip():
                if result:
                    break
                continue
            m = _SPOILER_LINE.match(line)
            if m and m["owner"] in PLAYERS and m["receiver"] in PLAYERS:
                result[(m["loc"], m["owner"])] = (m["item"], m["receiver"])
    return result
