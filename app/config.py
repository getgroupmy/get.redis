"""Runtime configuration. Every setting can be overridden with a GETREDIS_* env var (or .env)."""
from __future__ import annotations

import base64
import os
import platform
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
HELPER = Path("/usr/local/libexec/get-redis-launchd")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GETREDIS_", env_file=ROOT / ".env", extra="ignore")

    # --- required secrets -------------------------------------------------
    admin_token: str  # owner fallback for the console and the first sign-in; 24+ chars
    secret_key: str  # base64 of 32 random bytes: signs sessions, derives the console's Redis password

    # --- paths ------------------------------------------------------------
    data_dir: Path = ROOT / "data"  # database, instance configs, Redis data and logs
    redis_server: str = ""  # default: Homebrew's redis-server, else the one on PATH

    # --- instances --------------------------------------------------------
    port_start: int = 6379  # first host port; new instances take the next free one
    tailscale_ip: str = ""  # e.g. 100.101.102.103: instances may also listen here (optional per instance)
    memory_budget_mb: int = 0  # total maxmemory of all instances; 0 = 75% of this machine's RAM
    docker_host: str = "host.docker.internal"  # how containers on this Mac reach the host
    supervisor: str = "auto"  # launchd (macOS service per instance) | process (dev / Linux / tests) | auto

    # --- console ------------------------------------------------------------
    public_url: str = ""  # e.g. https://redis.getcdn.link (the Cloudflare tunnel in front of the console)

    # --- cache API (/cache/v1, for apps that cannot reach Redis, e.g. cloud functions) --------
    api_max_value_kb: int = 512  # largest value one PUT may store
    api_max_ttl_seconds: int = 30 * 86400  # every value expires; this is the longest allowed
    api_rate_per_second: int = 200  # per API key, with a burst of twice this

    @field_validator("admin_token")
    @classmethod
    def _admin_token_strong(cls, v: str) -> str:
        if len(v) < 24:
            raise ValueError("GETREDIS_ADMIN_TOKEN must be at least 24 characters")
        return v

    @field_validator("secret_key")
    @classmethod
    def _secret_key_valid(cls, v: str) -> str:
        try:
            raw = base64.b64decode(v, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("GETREDIS_SECRET_KEY must be base64") from exc
        if len(raw) != 32:
            raise ValueError("GETREDIS_SECRET_KEY must decode to exactly 32 bytes")
        return v

    @field_validator("supervisor")
    @classmethod
    def _supervisor_known(cls, v: str) -> str:
        if v not in ("auto", "launchd", "process"):
            raise ValueError("GETREDIS_SUPERVISOR must be auto, launchd or process")
        return v

    @property
    def secret_bytes(self) -> bytes:
        return base64.b64decode(self.secret_key)

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.data_dir / 'get-redis.db'}"

    @property
    def redis_server_path(self) -> str:
        if self.redis_server:
            return self.redis_server
        for p in ("/opt/homebrew/bin/redis-server", "/usr/local/bin/redis-server"):
            if os.access(p, os.X_OK):
                return p
        return shutil.which("redis-server") or "redis-server"

    @property
    def supervisor_kind(self) -> str:
        if self.supervisor != "auto":
            return self.supervisor
        return "launchd" if platform.system() == "Darwin" and HELPER.exists() else "process"

    @property
    def budget_mb(self) -> int:
        return self.memory_budget_mb or int(total_ram_mb() * 0.75)


def total_ram_mb() -> int:
    try:
        if platform.system() == "Darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout
            return int(out.strip()) // (1024 * 1024)
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except Exception:  # noqa: BLE001
        pass
    return 8192


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
