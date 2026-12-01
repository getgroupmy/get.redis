"""Instances: one redis-server per app, its config file, ACL file, data folder and service.

The database is the source of truth. redis.conf and users.acl are written from it (never edit
them by hand: the console rewrites them at every start and change). App and monitoring
passwords are stored only as SHA-256 hashes, the form Redis' ACL file takes, so they are shown
once and can only be replaced, not recovered. The console signs in to each instance as its own
"console" user, whose password is derived from GETREDIS_SECRET_KEY and never stored.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import shutil
import socket
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import Instance, audit
from .supervisor import SupervisorError, get_supervisor

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,30}$")
RESERVED = {"default", "console", "monitor", "deleted", "admin", "root"}

# Workload profiles (CLAUDE.md, "Workload profiles").
PROFILES: dict[str, dict] = {
    "cache": {
        "label": "Cache: least-recently-used keys are evicted when full; nothing written to disk",
        "policy": "allkeys-lru", "default_mb": 256,
        "persistence": ['save ""', "appendonly no"],
    },
    "queue": {
        "label": "Queue / jobs (BullMQ, Sidekiq, Celery): never evicts; append-only file + snapshots",
        "policy": "noeviction", "default_mb": 512,
        "persistence": ["save 3600 1 300 100 60 10000", "appendonly yes", "appendfsync everysec",
                        "aof-use-rdb-preamble yes"],
    },
    "session": {
        "label": "Sessions / auth: evicts only keys with an expiry; append-only file + snapshots",
        "policy": "volatile-lru", "default_mb": 256,
        "persistence": ["save 3600 1 300 100 60 10000", "appendonly yes", "appendfsync everysec",
                        "aof-use-rdb-preamble yes"],
    },
}

# The app's user can do everything an app needs, but not wipe, reconfigure, stop or spy on the server.
APP_DENY = ("-flushall -flushdb -keys -config +config|get -debug -shutdown -monitor -acl -module -save -bgsave "
            "-bgrewriteaof -replicaof -slaveof -failover -sync -psync -swapdb -client|kill -client|pause")
# What a metrics exporter (e.g. redis_exporter) needs, read only.
MONITOR_ALLOW = ("+ping +info +config|get +client|list +client|info +slowlog|get +slowlog|len +latency|latest "
                 "+select +scan +type +strlen +llen +scard +zcard +hlen +xlen +pfcount +dbsize +memory|usage")


class InstanceError(ValueError):
    """A request that cannot be done (shown to the user as is)."""


# --- paths and secrets -----------------------------------------------------------------------
def paths(name: str) -> dict[str, Path]:
    d = get_settings().data_dir
    return {"conf_dir": d / "instances" / name, "conf": d / "instances" / name / "redis.conf",
            "acl": d / "instances" / name / "users.acl", "data": d / "redis" / name, "log": d / "logs" / f"{name}.log"}


def sha(password: str) -> str:
    return hashlib.sha256(password.encode()).hexdigest()


def console_password(name: str) -> str:
    return hmac.new(get_settings().secret_bytes, b"console|" + name.encode(), hashlib.sha256).hexdigest()


def new_password() -> str:
    return secrets.token_hex(32)  # URL-safe: goes straight into redis:// URLs


# --- files -------------------------------------------------------------------------------------
def _q(p: Path | str) -> str:
    return '"' + str(p).replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_conf(inst: Instance) -> str:
    s = get_settings()
    p = paths(inst.name)
    prof = PROFILES[inst.kind]
    bind = ["127.0.0.1", "-::1"]
    if inst.tailscale and s.tailscale_ip:
        bind.append("-" + s.tailscale_ip)  # "-": skip it (instead of failing) while Tailscale is down
    lines = [
        f"# get.redis instance '{inst.name}' ({inst.kind}). Written by the console: change it there, not here.",
        f"port {inst.port}",
        "bind " + " ".join(bind),
        "protected-mode yes",
        f"dir {_q(p['data'])}",
        f"logfile {_q(p['log'])}",
        f"aclfile {_q(p['acl'])}",
        f"maxmemory {inst.maxmemory_mb}mb",
        f"maxmemory-policy {prof['policy']}",
        *prof["persistence"],
        "tcp-keepalive 300",
        "timeout 0",
        "databases 16",
        "slowlog-log-slower-than 10000",
        "slowlog-max-len 256",
        "latency-monitor-threshold 100",
    ]
    return "\n".join(lines) + "\n"


def render_acl(inst: Instance) -> str:
    return "\n".join([
        "user default off resetchannels -@all",
        f"user console on #{sha(console_password(inst.name))} ~* &* +@all",
        f"user {inst.name} on #{inst.app_pass_hash} ~* &* +@all {APP_DENY}",
        f"user monitor on #{inst.monitor_pass_hash} ~* resetchannels -@all {MONITOR_ALLOW}",
    ]) + "\n"


def write_files(inst: Instance) -> None:
    p = paths(inst.name)
    for key in ("conf_dir", "data"):
        p[key].mkdir(parents=True, exist_ok=True)
    p["log"].parent.mkdir(parents=True, exist_ok=True)
    for key, text in (("conf", render_conf(inst)), ("acl", render_acl(inst))):
        tmp = p[key].with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(p[key])


# --- connecting --------------------------------------------------------------------------------
def client(inst: Instance, db: int = 0, timeout: float = 3.0):
    import redis
    return redis.Redis(host="127.0.0.1", port=inst.port, db=db, username="console",
                       password=console_password(inst.name), socket_timeout=timeout, socket_connect_timeout=timeout)


def ping(inst: Instance) -> bool:
    try:
        return bool(client(inst, timeout=1.0).ping())
    except Exception:  # noqa: BLE001
        return False


def wait_ready(inst: Instance, seconds: float = 30) -> None:
    end = time.time() + seconds
    while time.time() < end:
        if ping(inst):
            return
        time.sleep(0.2)
    tail = ""
    try:
        tail = "\n".join(paths(inst.name)["log"].read_text(errors="replace").splitlines()[-8:])
    except OSError:
        pass
    raise InstanceError(f"'{inst.name}' did not answer on port {inst.port} within {int(seconds)} s." + (f"\nLog:\n{tail}" if tail else ""))


def urls(inst: Instance, password: str | None = None, user: str | None = None) -> dict[str, str]:
    """Connection strings. Without the password a placeholder is shown (it is never stored)."""
    s = get_settings()
    u = user or inst.name
    pw = quote(password, safe="") if password else "<password>"
    out = {"local": f"redis://{u}:{pw}@127.0.0.1:{inst.port}/0",
           "docker": f"redis://{u}:{pw}@{s.docker_host}:{inst.port}/0"}
    if inst.tailscale and s.tailscale_ip:
        out["tailscale"] = f"redis://{u}:{pw}@{s.tailscale_ip}:{inst.port}/0"
    return out


# --- ports and memory ------------------------------------------------------------------------
def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def next_port(db: Session) -> int:
    used = set(db.scalars(select(Instance.port)))
    port = get_settings().port_start
    while port in used or not port_free(port):
        port += 1
        if port > 65000:
            raise InstanceError("no free port")
    return port


def memory_used(db: Session, excluding: str | None = None) -> int:
    return sum(i.maxmemory_mb for i in db.scalars(select(Instance)) if i.name != excluding)


def _check_budget(db: Session, mb: int, excluding: str | None = None) -> None:
    budget = get_settings().budget_mb
    used = memory_used(db, excluding)
    if used + mb > budget:
        raise InstanceError(f"memory budget: {used} MB is already given to other instances and the budget is "
                            f"{budget} MB (GETREDIS_MEMORY_BUDGET_MB, default 75% of RAM), so {mb} MB does not fit")


# --- lifecycle -------------------------------------------------------------------------------
def create(db: Session, actor: str, name: str, kind: str, maxmemory_mb: int | None = None,
           port: int | None = None, tailscale: bool = False, note: str = "") -> tuple[Instance, dict]:
    name = name.strip().lower()
    if not NAME_RE.match(name) or name in RESERVED:
        raise InstanceError("name: 2-31 characters, a-z, 0-9, - and _, starting with a letter "
                            f"(not {', '.join(sorted(RESERVED))})")
    if kind not in PROFILES:
        raise InstanceError(f"type must be one of: {', '.join(PROFILES)}")
    if db.get(Instance, name) is not None:
        raise InstanceError(f"'{name}' already exists")
    mb = maxmemory_mb or PROFILES[kind]["default_mb"]
    if not 16 <= mb <= 262144:
        raise InstanceError("memory: 16 MB to 256 GB")
    _check_budget(db, mb)
    if port is None:
        port = next_port(db)
    else:
        if db.scalar(select(Instance).where(Instance.port == port)) is not None:
            raise InstanceError(f"port {port} belongs to another instance")
        if not 1024 < port < 65536 or not port_free(port):
            raise InstanceError(f"port {port} is in use or not allowed")
    if paths(name)["data"].exists() and any(paths(name)["data"].iterdir()):
        raise InstanceError(f"data/redis/{name} already holds data from an earlier instance: move it away first")
    app_pw, mon_pw = new_password(), new_password()
    inst = Instance(name=name, kind=kind, port=port, maxmemory_mb=mb, tailscale=tailscale, enabled=True,
                    app_pass_hash=sha(app_pw), monitor_pass_hash=sha(mon_pw), note=note[:200], created_by=actor)
    write_files(inst)
    try:
        get_supervisor().start(name, paths(name)["conf"])
        wait_ready(inst)
    except (SupervisorError, InstanceError) as exc:
        try:
            get_supervisor().remove(name)
        except SupervisorError:
            pass
        shutil.rmtree(paths(name)["conf_dir"], ignore_errors=True)
        raise InstanceError(f"could not start '{name}': {exc}") from exc
    db.add(inst)
    audit(db, actor, "instance.created", name, f"{kind}, port {port}, {mb} MB" + (", tailscale" if tailscale else ""))
    db.flush()
    return inst, {"app_password": app_pw, "monitor_password": mon_pw,
                  "urls": urls(inst, app_pw), "monitor_urls": urls(inst, mon_pw, "monitor")}


def get(db: Session, name: str) -> Instance:
    inst = db.get(Instance, name)
    if inst is None:
        raise LookupError(name)
    return inst


def start(db: Session, actor: str, inst: Instance) -> None:
    write_files(inst)
    try:
        get_supervisor().start(inst.name, paths(inst.name)["conf"])
    except SupervisorError as exc:
        raise InstanceError(str(exc)) from exc
    wait_ready(inst)
    inst.enabled = True
    audit(db, actor, "instance.started", inst.name)


def stop(db: Session, actor: str, inst: Instance) -> None:
    try:
        get_supervisor().stop(inst.name)
    except SupervisorError as exc:
        raise InstanceError(str(exc)) from exc
    inst.enabled = False
    audit(db, actor, "instance.stopped", inst.name, "stays stopped after a reboot until started")


def restart(db: Session, actor: str, inst: Instance) -> None:
    write_files(inst)
    try:
        get_supervisor().restart(inst.name, paths(inst.name)["conf"])
    except SupervisorError as exc:
        raise InstanceError(str(exc)) from exc
    wait_ready(inst)
    inst.enabled = True
    audit(db, actor, "instance.restarted", inst.name)


def change(db: Session, actor: str, inst: Instance, maxmemory_mb: int | None = None,
           tailscale: bool | None = None, note: str | None = None) -> list[str]:
    """Memory applies live (CONFIG SET) and is written to the file; Tailscale needs a restart."""
    done = []
    if note is not None and note != inst.note:
        inst.note = note[:200]
        done.append("note")
    if maxmemory_mb is not None and maxmemory_mb != inst.maxmemory_mb:
        if not 16 <= maxmemory_mb <= 262144:
            raise InstanceError("memory: 16 MB to 256 GB")
        _check_budget(db, maxmemory_mb, excluding=inst.name)
        inst.maxmemory_mb = maxmemory_mb
        write_files(inst)
        if ping(inst):
            client(inst).config_set("maxmemory", f"{maxmemory_mb}mb")
        done.append(f"memory {maxmemory_mb} MB")
    if tailscale is not None and tailscale != inst.tailscale:
        if tailscale and not get_settings().tailscale_ip:
            raise InstanceError("set GETREDIS_TAILSCALE_IP in .env first (the Mac's 100.x.y.z address)")
        inst.tailscale = tailscale
        write_files(inst)
        if inst.enabled:
            restart(db, actor, inst)
        done.append("tailscale " + ("on" if tailscale else "off"))
    if done:
        audit(db, actor, "instance.changed", inst.name, ", ".join(done))
    return done


def rotate(db: Session, actor: str, inst: Instance, which: str) -> dict:
    """New password for the app user or the monitoring user. Applied live with ACL LOAD."""
    if which not in ("app", "monitor"):
        raise InstanceError("which: app or monitor")
    pw = new_password()
    if which == "app":
        inst.app_pass_hash = sha(pw)
    else:
        inst.monitor_pass_hash = sha(pw)
    write_files(inst)
    if ping(inst):
        client(inst).execute_command("ACL", "LOAD")
    audit(db, actor, f"credentials.rotated_{which}", inst.name)
    user = inst.name if which == "app" else "monitor"
    return {"user": user, "password": pw, "urls": urls(inst, pw, user)}


def delete(db: Session, actor: str, inst: Instance, erase_data: bool = False) -> str:
    name = inst.name
    try:
        get_supervisor().remove(name)
    except SupervisorError as exc:
        raise InstanceError(str(exc)) from exc
    p = paths(name)
    shutil.rmtree(p["conf_dir"], ignore_errors=True)
    kept = ""
    if p["data"].exists():
        if erase_data:
            shutil.rmtree(p["data"], ignore_errors=True)
        else:
            dest = get_settings().data_dir / "deleted" / f"{name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p["data"]), dest)
            kept = str(dest)
    db.delete(inst)
    audit(db, actor, "instance.deleted", name, f"data kept in {kept}" if kept else "data erased")
    return kept


def reconcile(db: Session) -> list[str]:
    """At console start: rewrite every instance's files and start the enabled ones that are down."""
    problems = []
    sup = get_supervisor()
    for inst in db.scalars(select(Instance)):
        write_files(inst)
        if inst.enabled and not ping(inst):
            try:
                if not sup.running(inst.name):
                    sup.start(inst.name, paths(inst.name)["conf"])
                wait_ready(inst, 30)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{inst.name}: {exc}")
    return problems
