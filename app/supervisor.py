"""Starting and stopping redis-server processes.

launchd: every instance is its own macOS LaunchDaemon (my.getride.redis.<name>): it starts at
         boot before anyone logs in, runs as you, and macOS restarts it if it stops. The console
         asks the root-owned helper installed by scripts/install_service.sh to load and unload it
         (sudo without a password for that one program only).
process: the console starts redis-server itself (daemonized, with a pid file). For development,
         Linux and the tests; instances stay up when the console stops, and the console starts
         the enabled ones again when it starts.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

from .config import HELPER, get_settings


class SupervisorError(RuntimeError):
    pass


def label(name: str) -> str:
    return f"my.getride.redis.{name}"


class ProcessSupervisor:
    kind = "process"

    def _pidfile(self, name: str) -> Path:
        return get_settings().data_dir / "run" / f"{name}.pid"

    def _pid(self, name: str) -> int | None:
        p = self._pidfile(name)
        try:
            pid = int(p.read_text().strip())
            os.kill(pid, 0)
            return pid
        except (OSError, ValueError):
            return None

    def running(self, name: str) -> bool:
        return self._pid(name) is not None

    def start(self, name: str, conf: Path) -> None:
        if self.running(name):
            return
        pidfile = self._pidfile(name)
        pidfile.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run([get_settings().redis_server_path, str(conf), "--daemonize", "yes", "--pidfile", str(pidfile)],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise SupervisorError((r.stderr or r.stdout).strip()[-800:] or "redis-server did not start")

    def stop(self, name: str) -> None:
        pid = self._pid(name)
        if pid is None:
            return
        os.kill(pid, signal.SIGTERM)  # redis saves (if persistence is on) and exits
        for _ in range(150):
            if self._pid(name) is None:
                return
            time.sleep(0.1)
        raise SupervisorError(f"redis-server (pid {pid}) did not stop within 15 s")

    def restart(self, name: str, conf: Path) -> None:
        self.stop(name)
        self.start(name, conf)

    def remove(self, name: str) -> None:
        self.stop(name)
        self._pidfile(name).unlink(missing_ok=True)


class LaunchdSupervisor:
    kind = "launchd"

    def _helper(self, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
        if not HELPER.exists():
            raise SupervisorError(f"{HELPER} is missing: run scripts/install_service.sh once")
        r = subprocess.run(["sudo", "-n", str(HELPER), *args], capture_output=True, text=True, timeout=timeout)
        return r

    def _ok(self, *args: str) -> None:
        r = self._helper(*args)
        if r.returncode != 0:
            raise SupervisorError((r.stderr or r.stdout).strip()[-800:] or f"helper {' '.join(args)} failed")

    def running(self, name: str) -> bool:
        return self._helper("status", name, timeout=15).returncode == 0

    def start(self, name: str, conf: Path) -> None:  # noqa: ARG002 - the helper knows the path
        self._ok("start", name)

    def stop(self, name: str) -> None:
        self._ok("stop", name)

    def restart(self, name: str, conf: Path) -> None:  # noqa: ARG002
        self._ok("restart", name)

    def remove(self, name: str) -> None:
        self._ok("stop", name)


_cache: dict[str, object] = {}


def get_supervisor():
    kind = get_settings().supervisor_kind
    if kind not in _cache:
        _cache[kind] = LaunchdSupervisor() if kind == "launchd" else ProcessSupervisor()
    return _cache[kind]
