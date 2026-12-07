from __future__ import annotations

import subprocess

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import cache_api, inspect, instances
from ..auth import hash_password, need, require_admin
from ..config import HELPER, get_settings, total_ram_mb
from ..db import AdminUser, ApiKey, AuditLog, Instance, audit, get_db, utcnow
from ..instances import PROFILES, InstanceError
from ..permissions import ROLES, Ctx
from ..supervisor import get_supervisor

router = APIRouter(prefix="/admin/api", tags=["admin"], dependencies=[Depends(require_admin)])


def _inst(db: Session, name: str) -> Instance:
    inst = db.get(Instance, name)
    if inst is None:
        raise HTTPException(404, "instance not found")
    return inst


def _fail(exc: Exception) -> HTTPException:
    if isinstance(exc, InstanceError):
        return HTTPException(409, str(exc))
    return HTTPException(502, f"Redis: {exc}"[:500])


def _out(inst: Instance, live: dict | None = None) -> dict:
    return {"name": inst.name, "kind": inst.kind, "port": inst.port, "maxmemory_mb": inst.maxmemory_mb,
            "policy": PROFILES[inst.kind]["policy"], "tailscale": inst.tailscale, "enabled": inst.enabled,
            "note": inst.note, "created_by": inst.created_by, "created_at": inst.created_at.isoformat() + "Z",
            "urls": instances.urls(inst), "monitor_urls": instances.urls(inst, user="monitor"),
            **({"live": live} if live is not None else {})}


def _budget(db: Session) -> dict:
    s = get_settings()
    return {"budget_mb": s.budget_mb, "used_mb": instances.memory_used(db), "ram_mb": total_ram_mb(),
            "auto": not s.memory_budget_mb}


# --- instances ------------------------------------------------------------------------------
@router.get("/instances")
def list_instances(db: Session = Depends(get_db), ctx: Ctx = Depends(need("instances.view"))):
    items = [_out(i, inspect.summary(i)) for i in db.scalars(select(Instance).order_by(Instance.port))]
    return {"items": items, "budget": _budget(db), "next_port": instances.next_port(db),
            "profiles": {k: {"label": v["label"], "policy": v["policy"], "default_mb": v["default_mb"]} for k, v in PROFILES.items()},
            "tailscale_ip": get_settings().tailscale_ip or None,
            "can": {p: ctx.can(p) for p in ("instances.manage", "instances.delete", "credentials.rotate", "apikeys.manage", "keys.view", "keys.delete")}}


class NewInstance(BaseModel):
    name: str = Field(min_length=2, max_length=31)
    kind: str
    maxmemory_mb: int | None = None
    port: int | None = None
    tailscale: bool = False
    note: str = Field(default="", max_length=200)


@router.post("/instances", status_code=201)
def create_instance(body: NewInstance, db: Session = Depends(get_db), ctx: Ctx = Depends(need("instances.manage"))):
    try:
        inst, secrets_ = instances.create(db, ctx.actor, body.name, body.kind, body.maxmemory_mb, body.port,
                                          body.tailscale, body.note)
    except InstanceError as exc:
        raise _fail(exc) from exc
    # The passwords are shown exactly once.
    return {**_out(inst), **secrets_}


@router.get("/instances/{name}")
def get_instance(name: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("instances.view"))):
    inst = _inst(db, name)
    live = inspect.summary(inst)
    out = _out(inst, live)
    out["conf"] = instances.render_conf(inst)
    out["service"] = {"supervisor": get_supervisor().kind, "running": get_supervisor().running(inst.name)}
    if live.get("up"):
        try:
            out["slowlog"] = inspect.slowlog(inst)
            out["clients"] = inspect.clients(inst)
        except Exception as exc:  # noqa: BLE001
            out["error"] = str(exc)[:300]
    try:
        out["log"] = "\n".join(instances.paths(name)["log"].read_text(errors="replace").splitlines()[-40:])
    except OSError:
        out["log"] = ""
    rows = db.scalars(select(AuditLog).where(AuditLog.instance == name).order_by(AuditLog.id.desc()).limit(50))
    out["audit"] = [{"at": a.at.isoformat() + "Z", "actor": a.actor, "action": a.action, "detail": a.detail} for a in rows] \
        if ctx.can("audit.view") else []
    out["can"] = {p: ctx.can(p) for p in ("instances.manage", "instances.delete", "credentials.rotate", "apikeys.manage", "keys.view", "keys.delete")}
    return out


class Change(BaseModel):
    maxmemory_mb: int | None = None
    tailscale: bool | None = None
    note: str | None = Field(default=None, max_length=200)


@router.patch("/instances/{name}")
def change_instance(name: str, body: Change, db: Session = Depends(get_db), ctx: Ctx = Depends(need("instances.manage"))):
    inst = _inst(db, name)
    try:
        done = instances.change(db, ctx.actor, inst, body.maxmemory_mb, body.tailscale, body.note)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc
    return {**_out(inst), "changed": done}


# --- cache API keys (/cache/v1); before /instances/{name}/{action} ------------------------------------------------------------------
class NewApiKey(BaseModel):
    label: str = Field("app", max_length=80)


@router.get("/instances/{name}/api-keys")
def api_keys(name: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("instances.view"))):
    _inst(db, name)
    rows = db.scalars(select(ApiKey).where(ApiKey.instance == name).order_by(ApiKey.id.desc()))
    return [cache_api.key_out(k) for k in rows]


@router.post("/instances/{name}/api-keys", status_code=201)
def api_key_create(name: str, body: NewApiKey, db: Session = Depends(get_db),
                   ctx: Ctx = Depends(need("apikeys.manage"))):
    inst = _inst(db, name)
    try:
        row, token = cache_api.make_key(db, inst, body.label, ctx.actor)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    audit(db, ctx.actor, "apikey.created", name, f"{row.label} ({row.hint}...)")
    s = get_settings()
    base = (s.public_url or "https://redis.getcdn.link").rstrip("/")
    return {**cache_api.key_out(row), "key": token, "url": f"{base}/cache/v1/{name}/",
            "live_url": f"{base}/live/v1/{name}"}


@router.delete("/instances/{name}/api-keys/{key_id}")
def api_key_revoke(name: str, key_id: int, db: Session = Depends(get_db),
                   ctx: Ctx = Depends(need("apikeys.manage"))):
    row = db.get(ApiKey, key_id)
    if row is None or row.instance != name:
        raise HTTPException(404, "key not found")
    if row.revoked_at is None:
        row.revoked_at = utcnow()
        audit(db, ctx.actor, "apikey.revoked", name, f"{row.label} ({row.hint}...)")
    return cache_api.key_out(row)


@router.post("/instances/{name}/{action}")
def act(name: str, action: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("instances.manage"))):
    if action not in ("start", "stop", "restart"):
        raise HTTPException(404, "unknown action")
    inst = _inst(db, name)
    try:
        getattr(instances, action)(db, ctx.actor, inst)
    except Exception as exc:  # noqa: BLE001
        db.commit()  # keep the audit of what did happen
        raise _fail(exc) from exc
    return _out(inst, inspect.summary(inst))


class Rotate(BaseModel):
    which: str = "app"


@router.post("/instances/{name}/rotate/password")
def rotate(name: str, body: Rotate, db: Session = Depends(get_db), ctx: Ctx = Depends(need("credentials.rotate"))):
    inst = _inst(db, name)
    try:
        return instances.rotate(db, ctx.actor, inst, body.which)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc


@router.delete("/instances/{name}")
def delete_instance(name: str, confirm: str, erase_data: bool = False, db: Session = Depends(get_db),
                    ctx: Ctx = Depends(need("instances.delete"))):
    inst = _inst(db, name)
    if confirm != name:
        raise HTTPException(422, "type the instance name to confirm")
    try:
        kept = instances.delete(db, ctx.actor, inst, erase_data)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc
    # Its cache API keys stop working with it (a new instance of the same name gets new ones).
    for k in db.scalars(select(ApiKey).where(ApiKey.instance == name, ApiKey.revoked_at.is_(None))):
        k.revoked_at = utcnow()
    return {"deleted": name, "data_kept_in": kept or None}


# --- keys -------------------------------------------------------------------------------------
def _db_index(db_: int) -> int:
    if not 0 <= db_ <= 15:
        raise HTTPException(422, "db: 0-15")
    return db_


@router.get("/instances/{name}/keys")
def keys(name: str, db_: int = Query(0, alias="db"), cursor: int = 0, match: str = "*", count: int = 200,
         db: Session = Depends(get_db), ctx: Ctx = Depends(need("keys.view"))):
    inst, db_ = _inst(db, name), _db_index(db_)
    try:
        return inspect.scan(inst, db_, cursor, match[:200], count)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc


@router.get("/instances/{name}/key")
def key_value(name: str, id: str, db_: int = Query(0, alias="db"), db: Session = Depends(get_db),  # noqa: A002
              ctx: Ctx = Depends(need("keys.view"))):
    inst, db_ = _inst(db, name), _db_index(db_)
    try:
        out = inspect.value(inst, db_, id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc
    audit(db, ctx.actor, "key.viewed", name, f"db{db_} {out['key'][:200]}")
    return out


@router.delete("/instances/{name}/key")
def key_delete(name: str, id: str, db_: int = Query(0, alias="db"), db: Session = Depends(get_db),  # noqa: A002
               ctx: Ctx = Depends(need("keys.delete"))):
    inst, db_ = _inst(db, name), _db_index(db_)
    try:
        n = inspect.delete_key(inst, db_, id)
        label = inspect.unkid(id).decode("utf-8", "backslashreplace")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc
    audit(db, ctx.actor, "key.deleted", name, f"db{db_} {label[:200]}")
    return {"deleted": n}


# --- audit trail -------------------------------------------------------------------------------
@router.get("/audit")
def audit_log(instance: str | None = None, limit: int = 200, db: Session = Depends(get_db),
              ctx: Ctx = Depends(need("audit.view"))):
    q = select(AuditLog).order_by(AuditLog.id.desc()).limit(max(1, min(limit, 1000)))
    if instance:
        q = q.where(AuditLog.instance == instance)
    return {"items": [{"at": a.at.isoformat() + "Z", "actor": a.actor, "action": a.action, "instance": a.instance,
                       "detail": a.detail} for a in db.scalars(q)]}


# --- console users (owners only) -----------------------------------------------------------
class NewAdmin(BaseModel):
    username: str = Field(min_length=3, max_length=60, pattern=r"^[a-zA-Z0-9._-]+$")
    password: str | None = Field(default=None, min_length=10, max_length=200)
    role: str = "viewer"


def _owners_left(db: Session, excluding: str | None = None) -> int:
    q = select(func.count()).select_from(AdminUser).where(AdminUser.role == "owner")
    if excluding:
        q = q.where(AdminUser.username != excluding)
    return db.scalar(q) or 0


@router.get("/roles")
def list_roles(ctx: Ctx = Depends(need("admins.manage"))):
    from ..permissions import PERMISSIONS
    return {"roles": {k: {"label": v["label"], "permissions": sorted(v["perms"])} for k, v in ROLES.items()},
            "permissions": PERMISSIONS}


@router.get("/admins")
def list_admins(db: Session = Depends(get_db), ctx: Ctx = Depends(need("admins.manage"))):
    return {"items": [{"username": a.username, "role": a.role, "created_at": a.created_at.isoformat() + "Z",
                       "last_login_at": a.last_login_at.isoformat() + "Z" if a.last_login_at else None}
                      for a in db.scalars(select(AdminUser).order_by(AdminUser.username))]}


@router.post("/admins", status_code=201)
def add_admin(body: NewAdmin, db: Session = Depends(get_db), ctx: Ctx = Depends(need("admins.manage"))):
    """Create a user, or for an existing username change its password and/or role."""
    if body.role not in ROLES:
        raise HTTPException(422, f"role must be one of: {', '.join(ROLES)}")
    name = body.username.lower()
    existing = db.get(AdminUser, name)
    if existing is not None:
        changed = []
        if existing.role != body.role:
            if existing.role == "owner" and _owners_left(db, excluding=name) == 0:
                raise HTTPException(409, "keep at least one owner")
            existing.role = body.role
            changed.append(f"role {body.role}")
        if body.password:
            existing.password_hash = hash_password(body.password)
            changed.append("password")
        audit(db, ctx.actor, "admin.changed", detail=f"{name}: {', '.join(changed) or 'nothing'}")
        return {"username": name, "role": existing.role, "changed": True}
    if not body.password:
        raise HTTPException(422, "a new user needs a password (10+ characters)")
    db.add(AdminUser(username=name, password_hash=hash_password(body.password), role=body.role))
    audit(db, ctx.actor, "admin.created", detail=f"{name} ({body.role})")
    return {"username": name, "role": body.role, "changed": False}


@router.delete("/admins/{username}", status_code=204)
def delete_admin(username: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("admins.manage"))):
    a = db.get(AdminUser, username.lower())
    if a is None:
        raise HTTPException(404, "no such user")
    if a.role == "owner" and _owners_left(db, excluding=a.username) == 0:
        raise HTTPException(409, "keep at least one owner")
    db.delete(a)
    audit(db, ctx.actor, "admin.deleted", detail=a.username)


# --- system: health checks, update, change log ---------------------------------------------
def _redis_version(path: str) -> str | None:
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10).stdout
        return next((p.split("=", 1)[1] for p in out.split() if p.startswith("v=")), out.strip() or None)
    except Exception:  # noqa: BLE001
        return None


@router.get("/doctor")
def doctor(db: Session = Depends(get_db), ctx: Ctx = Depends(need("instances.view"))):
    """Checks shown on the System tab (CLAUDE.md, "Verification checklist")."""
    s = get_settings()
    checks = []

    def add(ok: bool | None, name: str, detail: str) -> None:
        checks.append({"ok": ok, "name": name, "detail": detail})

    ver = _redis_version(s.redis_server_path)
    add(bool(ver), "redis-server", f"{s.redis_server_path} · version {ver}" if ver else
        f"not found at {s.redis_server_path}: brew install redis")
    sup = get_supervisor().kind
    add(sup == "launchd" or None, "Service manager", "launchd: every instance is a macOS startup service" if sup == "launchd"
        else "process: instances are started by the console (development / Linux); run scripts/install_service.sh on the Mac mini")
    if sup == "launchd":
        add(HELPER.exists(), "launchd helper", str(HELPER))
    b = _budget(db)
    add(b["used_mb"] <= b["budget_mb"], "Memory budget", f"{b['used_mb']} MB of {b['budget_mb']} MB given to instances "
        f"({'75% of ' + str(b['ram_mb']) + ' MB RAM' if b['auto'] else 'GETREDIS_MEMORY_BUDGET_MB'})")
    for inst in db.scalars(select(Instance).order_by(Instance.port)):
        live = inspect.summary(inst)
        if not inst.enabled:
            add(None, f"{inst.name}", "stopped (by choice)")
            continue
        if not live.get("up"):
            add(False, f"{inst.name}", f"not answering on port {inst.port}: {live.get('error', '')}")
            continue
        problems = []
        want_aof = inst.kind != "cache"
        if live["aof_enabled"] != want_aof:
            problems.append(f"append-only file {'off' if want_aof else 'on'} (expected {'on' if want_aof else 'off'})")
        if live.get("aof_last_write_status") not in (None, "ok"):
            problems.append("last AOF write failed")
        if live.get("rdb_last_bgsave_status") not in (None, "ok"):
            problems.append("last snapshot failed")
        if live.get("maxmemory_policy") != PROFILES[inst.kind]["policy"]:
            problems.append(f"policy {live.get('maxmemory_policy')}")
        if live.get("maxmemory") and live.get("used_memory", 0) > 0.9 * live["maxmemory"]:
            problems.append("over 90% of its memory")
        add(not problems, inst.name, "; ".join(problems) or f"up · {live.get('used_memory_human')} · {live.get('keys')} keys")
    add(bool(s.public_url) or None, "Console address", s.public_url or "GETREDIS_PUBLIC_URL not set")
    return {"checks": checks}


@router.get("/system")
def system_status(ctx: Ctx = Depends(need("system.update"))):
    from .. import system
    try:
        return system.check()
    except Exception as exc:  # noqa: BLE001 - e.g. no network to fetch
        return {**system.version(), "updatable": False, "reason": str(exc)[:300], "waiting": []}


@router.post("/system/update")
def system_update(db: Session = Depends(get_db), ctx: Ctx = Depends(need("system.update"))):
    from .. import system
    try:
        out = system.update()
    except system.UpdateError as exc:
        system.record({"status": "failed", "how": "console", "by": ctx.username or "token",
                       "from": system.version().get("commit"), "to": None, "error": str(exc)[:1000], "changes": []})
        audit(db, ctx.actor, "system.update_failed", detail=str(exc)[:300])
        db.commit()
        raise HTTPException(409, str(exc)) from exc
    system.record({"status": "updated", "how": "console", "by": ctx.username or "token",
                   "from": out["from"], "to": out["to"], "changes": out["applied"], "steps": out["steps"]})
    audit(db, ctx.actor, "system.updated", detail=f"{out['from']} -> {out['to']}")
    db.commit()
    system.restart_soon()
    return {**out, "restarting": True}


@router.get("/changelog")
def change_log(_: str = Depends(require_admin)):
    from .. import system
    return {"current": system.version(), "entries": system.changelog()}
