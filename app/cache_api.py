"""The cache API: GET / PUT / DELETE one value in a cache instance over HTTPS.

For apps that cannot reach Redis itself, such as cloud functions: Redis ports stay on
127.0.0.1 and Tailscale, and this API goes through the same Cloudflare tunnel as the
console (https://redis.getcdn.link/cache/v1/...).

What it can do is deliberately small:
- only cache instances (allkeys-lru, nothing is persisted), never a queue or a session store;
- one key at a time, GET, SET with an expiry, DEL: no raw commands, no SCAN, no FLUSH;
- every value expires (?ttl= seconds, at most GETREDIS_API_MAX_TTL_SECONDS) and is at most
  GETREDIS_API_MAX_VALUE_KB;
- keys live under "api:" in the instance, so they never mix with what an app writes natively;
- a key (Authorization: Bearer grc_...) belongs to one instance, is shown once, kept only as its
  SHA-256 hash, and can be revoked; each key is rate limited.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from sqlalchemy import select

from .config import get_settings
from .db import ApiKey, Instance, session_scope, utcnow
from .instances import client

KEY_RE = re.compile(r"^[A-Za-z0-9:._-]{1,200}$")
PREFIX = "api:"
TOKEN_PREFIX = "grc_"
NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

router = APIRouter(prefix="/cache/v1", tags=["cache API"])


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- per-key rate limit (token bucket, in memory) ---------------------------------------------
_buckets: dict[int, tuple[float, float]] = {}
_lock = threading.Lock()


def _allow(key_id: int) -> bool:
    rate = max(1, get_settings().api_rate_per_second)
    burst = 2.0 * rate
    now = time.monotonic()
    with _lock:
        tokens, at = _buckets.get(key_id, (burst, now))
        tokens = min(burst, tokens + (now - at) * rate)
        if tokens < 1:
            _buckets[key_id] = (tokens, now)
            return False
        _buckets[key_id] = (tokens - 1, now)
        return True


# --- who is calling -----------------------------------------------------------------------------
_last_seen: dict[int, float] = {}


def _caller(instance: str, authorization: str) -> Instance:
    if not authorization.startswith("Bearer " + TOKEN_PREFIX):
        raise HTTPException(401, "send Authorization: Bearer <cache API key>")
    h = token_hash(authorization[len("Bearer "):].strip())
    with session_scope() as db:
        key = db.scalars(select(ApiKey).where(ApiKey.key_hash == h)).first()
        # The same answer for an unknown key, a revoked one and another instance's key.
        if key is None or key.revoked_at is not None or key.instance != instance:
            raise HTTPException(401, "this key cannot use this instance")
        inst = db.get(Instance, instance)
        if inst is None or inst.kind != "cache":
            raise HTTPException(401, "this key cannot use this instance")
        if not _allow(key.id):
            raise HTTPException(429, "too many requests for this key", headers={"Retry-After": "1"})
        # Note when it was last used, at most once a minute per key.
        if time.monotonic() - _last_seen.get(key.id, -1e9) > 60:
            _last_seen[key.id] = time.monotonic()
            key.last_used_at = utcnow()
        db.expunge(inst)
        return inst


def _rkey(key: str) -> str:
    if not KEY_RE.match(key):
        raise HTTPException(422, "key: 1-200 of A-Z a-z 0-9 : . _ -")
    return PREFIX + key


def _redis(inst: Instance):
    return client(inst, timeout=2.0)


def _down(exc: Exception) -> HTTPException:
    return HTTPException(503, "the cache instance is not answering", headers={"Retry-After": "5"})


@router.get("/{instance}/{key}")
def get_value(instance: str, key: str, authorization: str = Header(default="")):
    inst, rk = _caller(instance, authorization), _rkey(key)
    try:
        r = _redis(inst)
        pipe = r.pipeline(transaction=False)
        pipe.get(rk)
        pipe.ttl(rk)
        value, ttl = pipe.execute()
    except Exception as exc:  # noqa: BLE001
        raise _down(exc) from exc
    if value is None:
        raise HTTPException(404, "not in the cache", headers=NO_STORE)
    return Response(value, media_type="application/octet-stream",
                    headers={**NO_STORE, "X-Cache-TTL": str(max(ttl, 0))})


@router.put("/{instance}/{key}", status_code=204)
async def put_value(instance: str, key: str, request: Request, ttl: int = Query(...),
                    authorization: str = Header(default="")):
    s = get_settings()
    inst, rk = _caller(instance, authorization), _rkey(key)
    if not 1 <= ttl <= s.api_max_ttl_seconds:
        raise HTTPException(422, f"ttl: 1-{s.api_max_ttl_seconds} seconds")
    limit = s.api_max_value_kb * 1024
    if int(request.headers.get("content-length") or 0) > limit:
        raise HTTPException(413, f"at most {s.api_max_value_kb} KB")
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise HTTPException(413, f"at most {s.api_max_value_kb} KB")
    try:
        _redis(inst).set(rk, body, ex=ttl)
    except Exception as exc:  # noqa: BLE001
        raise _down(exc) from exc
    return Response(status_code=204, headers=NO_STORE)


@router.delete("/{instance}/{key}")
def delete_value(instance: str, key: str, authorization: str = Header(default="")):
    inst, rk = _caller(instance, authorization), _rkey(key)
    try:
        n = _redis(inst).delete(rk)
    except Exception as exc:  # noqa: BLE001
        raise _down(exc) from exc
    return Response(f'{{"deleted": {int(n)}}}', media_type="application/json", headers=NO_STORE)


def key_out(k: ApiKey) -> dict:
    return {"id": k.id, "instance": k.instance, "label": k.label, "hint": k.hint, "created_by": k.created_by,
            "created_at": k.created_at.isoformat() + "Z",
            "last_used_at": k.last_used_at and k.last_used_at.isoformat() + "Z",
            "revoked_at": k.revoked_at and k.revoked_at.isoformat() + "Z"}


def make_key(db, inst: Instance, label: str, actor: str) -> tuple[ApiKey, str]:
    """A new key for a cache instance. The token is returned once and never kept."""
    if inst.kind != "cache":
        raise ValueError("the cache API is for cache instances only")
    label = label.strip()[:80] or "app"
    token = new_token()
    row = ApiKey(instance=inst.name, label=label, key_hash=token_hash(token), hint=token[:10],
                 created_by=actor[:80])
    db.add(row)
    db.flush()
    return row, token
