"""Read-only views of a running instance: health from INFO, the slow log and a key browser.

Keys are listed with SCAN and a COUNT, never KEYS. Values are previewed in bounded pieces
(the first 100 items, the first 4 KB of a string), so a huge key cannot stall the server.
"""
from __future__ import annotations

import base64
import time

from .db import Instance
from .instances import client

PREVIEW_ITEMS = 100
PREVIEW_BYTES = 4096


def _text(b: bytes | str | None) -> str | None:
    if b is None or isinstance(b, str):
        return b
    return b.decode("utf-8", errors="backslashreplace")


def kid(key: bytes) -> str:
    return base64.urlsafe_b64encode(key).decode()


def unkid(k: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(k.encode())
    except Exception as exc:  # noqa: BLE001
        raise ValueError("bad key id") from exc


def summary(inst: Instance) -> dict:
    try:
        info = client(inst, timeout=1.5).info("everything")
    except Exception as exc:  # noqa: BLE001
        return {"up": False, "error": str(exc)[:300]}
    hits, misses = info.get("keyspace_hits", 0), info.get("keyspace_misses", 0)
    keyspace = {k: v for k, v in info.items() if k.startswith("db") and isinstance(v, dict)}
    return {
        "up": True,
        "version": info.get("redis_version"),
        "uptime_seconds": info.get("uptime_in_seconds"),
        "pid": info.get("process_id"),
        "used_memory": info.get("used_memory"),
        "used_memory_human": info.get("used_memory_human"),
        "used_memory_peak_human": info.get("used_memory_peak_human"),
        "maxmemory": info.get("maxmemory"),
        "maxmemory_policy": info.get("maxmemory_policy"),
        "fragmentation": info.get("mem_fragmentation_ratio"),
        "clients": info.get("connected_clients"),
        "blocked_clients": info.get("blocked_clients"),
        "ops_per_sec": info.get("instantaneous_ops_per_sec"),
        "commands": info.get("total_commands_processed"),
        "keys": sum(v.get("keys", 0) for v in keyspace.values()),
        "expires": sum(v.get("expires", 0) for v in keyspace.values()),
        "keyspace": keyspace,
        "hit_rate": round(hits / (hits + misses), 4) if hits + misses else None,
        "evicted_keys": info.get("evicted_keys"),
        "expired_keys": info.get("expired_keys"),
        "rejected_connections": info.get("rejected_connections"),
        "aof_enabled": bool(info.get("aof_enabled")),
        "aof_last_write_status": info.get("aof_last_write_status"),
        "rdb_last_save_time": info.get("rdb_last_save_time"),
        "rdb_last_bgsave_status": info.get("rdb_last_bgsave_status"),
        "rdb_changes_since_last_save": info.get("rdb_changes_since_last_save"),
        "loading": bool(info.get("loading")),
    }


def slowlog(inst: Instance, n: int = 25) -> list[dict]:
    rows = client(inst).slowlog_get(n)
    return [{"id": r.get("id"), "at": r.get("start_time"), "micros": r.get("duration"),
             "command": _text(r.get("command"))[:300] if r.get("command") else "",
             "client": _text(r.get("client_address")), "name": _text(r.get("client_name"))} for r in rows]


def clients(inst: Instance) -> list[dict]:
    rows = client(inst).client_list()
    return [{"addr": r.get("addr"), "user": r.get("user"), "name": r.get("name"), "db": r.get("db"),
             "age": int(r.get("age", 0)), "idle": int(r.get("idle", 0)), "cmd": r.get("cmd")} for r in rows]


def scan(inst: Instance, db: int, cursor: int = 0, match: str = "*", count: int = 200) -> dict:
    r = client(inst, db=db)
    count = max(10, min(count, 1000))
    started = time.time()
    keys: list[bytes] = []
    # A few SCAN rounds so a sparse match still fills a page, bounded in time.
    while True:
        cursor, batch = r.scan(cursor=cursor, match=match or "*", count=count)
        keys.extend(batch)
        if cursor == 0 or len(keys) >= count or time.time() - started > 0.5:
            break
    keys = keys[: count * 2]
    pipe = r.pipeline(transaction=False)
    for k in keys:
        pipe.type(k)
        pipe.pttl(k)
    meta = pipe.execute() if keys else []
    items = [{"id": kid(k), "key": _text(k), "type": _text(meta[2 * i]), "ttl_ms": meta[2 * i + 1]}
             for i, k in enumerate(keys)]
    return {"cursor": cursor, "items": items}


def value(inst: Instance, db: int, key_id: str) -> dict:
    r = client(inst, db=db)
    key = unkid(key_id)
    kind = _text(r.type(key))
    out: dict = {"id": key_id, "key": _text(key), "type": kind, "ttl_ms": r.pttl(key)}
    try:
        out["memory_bytes"] = r.memory_usage(key)
    except Exception:  # noqa: BLE001
        out["memory_bytes"] = None
    if kind == "none":
        out["missing"] = True
    elif kind == "string":
        n = r.strlen(key)
        out.update(length=n, value=_text(r.getrange(key, 0, PREVIEW_BYTES - 1)), truncated=n > PREVIEW_BYTES)
    elif kind == "list":
        n = r.llen(key)
        out.update(length=n, items=[_text(x) for x in r.lrange(key, 0, PREVIEW_ITEMS - 1)], truncated=n > PREVIEW_ITEMS)
    elif kind == "hash":
        n = r.hlen(key)
        _, fields = r.hscan(key, 0, count=PREVIEW_ITEMS)
        out.update(length=n, fields=[[_text(f), _text(v)] for f, v in list(fields.items())[:PREVIEW_ITEMS]],
                   truncated=n > len(fields))
    elif kind == "set":
        n = r.scard(key)
        _, members = r.sscan(key, 0, count=PREVIEW_ITEMS)
        out.update(length=n, items=[_text(m) for m in list(members)[:PREVIEW_ITEMS]], truncated=n > len(members))
    elif kind == "zset":
        n = r.zcard(key)
        out.update(length=n, scored=[[_text(m), s] for m, s in r.zrange(key, 0, PREVIEW_ITEMS - 1, withscores=True)],
                   truncated=n > PREVIEW_ITEMS)
    elif kind == "stream":
        n = r.xlen(key)
        entries = r.xrevrange(key, count=min(50, PREVIEW_ITEMS))
        out.update(length=n, entries=[[_text(eid), {_text(f): _text(v) for f, v in fields.items()}] for eid, fields in entries],
                   truncated=n > len(entries), note="newest first")
    else:
        out["note"] = f"preview not available for type {kind}"
    for field in ("value",):
        if out.get(field) is not None and len(out[field]) > PREVIEW_BYTES * 4:
            out[field] = out[field][: PREVIEW_BYTES * 4]
    return out


def delete_key(inst: Instance, db: int, key_id: str) -> int:
    return int(client(inst, db=db).unlink(unkid(key_id)))
