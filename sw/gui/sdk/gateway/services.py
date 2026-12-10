"""kHEEP Calm's services, run in the background from its own folder.

The GUI knows kHEEP Calm only through its ``make`` targets: it never reads
its configuration, so whether the cloud is Floci or AWS is decided there
(``kheep-calm/.env``) and nothing here changes when it moves::

    make stack-up      the cloud ready (one shot)        -> "cloud"
    make gateway       node link <-> cloud (runs)        -> "gateway"
    make dashboard     the operator's page (runs)        -> "dashboard"
    make status        envs=, templates=, env=, cloud=up|down, dashboard_url=

Every target that touches the cloud gets ``ENV=<target>`` (Floci, AWS, ...):
the GUI picks among the environments ``make status`` lists, nothing more.
    make provision NODE=<id>, make node-firmware NODE=<id> FORWARDER=<path>

Each runs as ``make -C <kheep-calm> <target> PYTHON=<its python>`` in its own
process group (stopped with the group), its output going to ``on_line``.
"""

from __future__ import annotations

import os
from pathlib import Path
import signal
import socket
import subprocess
import threading
from typing import Callable, Dict, List, Optional

HOME = Path.home()
ENV_NAMES = ("kHEEP-calm", "kheep_calm", "kheep-calm")
CONDA_ROOTS = (HOME / "anaconda3", HOME / "miniconda3", HOME / "miniforge3", HOME / "mambaforge")


def default_python() -> str:
    """kHEEP Calm's conda env, if one is found; ``python3`` otherwise."""
    for root in CONDA_ROOTS:
        for name in ENV_NAMES:
            python = root / "envs" / name / "bin" / "python"
            if python.exists():
                return str(python)
    return "python3"


def is_kheep(path: Path) -> bool:
    return (path / "Makefile").is_file() and (path / "kheep").is_dir()


def port_open(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.05):
            return True
    except OSError:
        return False


class Service:
    """One ``make`` target in the background: start, stop, its output, its exit."""

    def __init__(self, name: str, target: str, on_line: Callable[[str, str], None],
                 on_exit: Callable[[str, int], None]) -> None:
        self.name, self.target = name, target
        self.on_line, self.on_exit = on_line, on_exit
        self.process: Optional[subprocess.Popen] = None

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self, kheep: Path, python: str, *variables: str) -> None:
        if self.running:
            return
        command = ["make", "--no-print-directory", "-C", str(kheep), self.target,
                   f"PYTHON={python}", *variables]
        self.process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, start_new_session=True,
            env=dict(os.environ, PYTHONUNBUFFERED="1"))
        process = self.process

        def read() -> None:
            for line in process.stdout:
                self.on_line(self.name, line.rstrip())
            self.on_exit(self.name, process.wait())

        threading.Thread(target=read, name=f"kheep-{self.name}", daemon=True).start()

    def stop(self) -> None:
        process = self.process
        if process is None or process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)  # make and what it started
        except (ProcessLookupError, PermissionError):
            return

        def reap() -> None:
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

        threading.Thread(target=reap, daemon=True).start()


def status(kheep: Path, python: str, env: str = "", timeout: float = 20.0) -> Dict[str, str]:
    """``make status`` (of ``env``; "" for kHEEP Calm's default) as a dict ({} if no answer)."""
    try:
        out = subprocess.run(["make", "--no-print-directory", "-s", "-C", str(kheep), "status",
                              f"PYTHON={python}", *([f"ENV={env}"] if env else [])],
                             capture_output=True, text=True,
                             timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    pairs = (line.partition("=") for line in out.stdout.splitlines())
    return {key.strip(): value.strip() for key, sep, value in pairs if sep}


def node_ids(kheep: Path) -> List[str]:
    """The nodes kHEEP Calm has keys for (``keys/node/<id>.json``)."""
    folder = kheep / "keys" / "node"
    try:
        return sorted(p.stem for p in folder.glob("*.json"))
    except OSError:
        return []
