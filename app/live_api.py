"""The live locations API: where an app's online drivers are, kept in a cache instance.

For an app whose drivers report where they are every few seconds and whose server asks "who is
near this pickup?" (GET.ride's dispatch). Redis's GEO commands answer that in a millisecond; the
app's own database stays the record of who is online and keeps its own, less frequent copy, so
this is only ever a faster answer, never the only one.

Two callers, two kinds of credential:

- The app's server, with the instance's cache API key (Authorization: Bearer grc_...):
  ``POST /live/v1/<instance>/nearby`` and ``GET /live/v1/<instance>/status``.
- A driver's phone, with a ticket the app's server signs for that driver
  (Authorization: Bearer glt_...): ``POST /live/v1/<instance>/presence``. The phone never holds
  the cache API key. A ticket is::

      glt_<key ref>.<expiry, unix seconds>.<driver id>.<signature>

  where the key ref is the first 16 characters of the hex SHA-256 of the cache API key, and the
  signature is the hex HMAC-SHA256 of ``<instance>|<key ref>|<driver id>|<expiry>``
  keyed with the hex SHA-256 of the cache API key, which is exactly what this console keeps of
  the key (api_keys.key_hash). The app's server, which holds the key, signs; the console checks
  without ever holding the key. A ticket lasts at most TICKET_MAX_SECONDS; revoking the key ends
  every ticket signed with it.

Kept small, like the cache API: cache instances only; two keys under ``api:live:`` (a GEO set and
a sorted set of when each driver was last heard from); no raw commands; positions older than
STALE_SECONDS are dropped as they are found; a per-driver and a per-key rate limit.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import re
import threading
import time

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from .cache_api import TOKEN_PREFIX, NO_STORE, _allow, _caller, _redis, token_hash
from .db import ApiKey, Instance, session_scope

TICKET_PREFIX = "glt_"
GEO_KEY = "api:live:geo"
SEEN_KEY = "api:live:seen"
TICKET_MAX_SECONDS = 15 * 60  # the longest a ticket may run from now
STALE_SECONDS = 600  # a driver not heard from for this long is removed
MAX_DRIVERS = 200_000  # the most drivers one instance keeps
PRESENCE_PER_SECOND = 1.0  # per driver, with a burst of PRESENCE_BURST
PRESENCE_BURST = 4.0
PRUNE_BATCH = 500
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_TICKET = re.compile(r"^glt_([0-9a-f]{16})\.(\d{9,11})\.([0-9a-f-]{36})\.([0-9a-f]{64})$")

router = APIRouter(prefix="/live/v1", tags=["live locations API"])


def ticket_signature(key_hash: str, instance: str, driver: str, expires: int) -> str:
    """What the app's server signs; key_hash is the hex SHA-256 of the cache API key."""
    msg = f"{instance}|{key_hash[:16]}|{driver}|{expires}".encode()
    return hmac.new(key_hash.encode(), msg, hashlib.sha256).hexdigest()


def make_ticket(key: str, instance: str, driver: str, expires: int) -> str:
    """A ticket as the app's server makes one (the tests use it)."""
    h = token_hash(key)
    return f"{TICKET_PREFIX}{h[:16]}.{expires}.{driver}.{ticket_signature(h, instance, driver, expires)}"


# --- per-driver rate limit (token bucket, in memory) -----------------------------------------
_driver_buckets: dict[str, tuple[float, float]] = {}
_dlock = threading.Lock()


def _driver_allow(driver: str) -> bool:
    now = time.monotonic()
    with _dlock:
        if len(_driver_buckets) > 4 * MAX_DRIVERS:
            _driver_buckets.clear()
        tokens, at = _driver_buckets.get(driver, (PRESENCE_BURST, now))
        tokens = min(PRESENCE_BURST, tokens + (now - at) * PRESENCE_PER_SECOND)
        if tokens < 1:
            _driver_buckets[driver] = (tokens, now)
            return False
        _driver_buckets[driver] = (tokens - 1, now)
        return True


def _ticket_driver(instance: str, authorization: str) -> tuple[Instance, str]:
    """The instance and driver a phone's ticket is for; 401 for anything else."""
    refused = HTTPException(401, "this ticket cannot use this instance")
    if not authorization.startswith("Bearer " + TICKET_PREFIX):
        raise HTTPException(401, "send Authorization: Bearer <ticket>")
    m = _TICKET.match(authorization[len("Bearer "):].strip())
    if not m:
        raise refused
    ref, expires, driver, sig = m[1], int(m[2]), m[3], m[4]
    now = int(time.time())
    if not _UUID.match(driver) or expires < now or expires > now + TICKET_MAX_SECONDS:
        raise refused
    with session_scope() as db:
        key = db.scalars(select(ApiKey).where(ApiKey.key_hash.startswith(ref), ApiKey.instance == instance,
                                              ApiKey.revoked_at.is_(None))).first()
        if key is None:
            raise refused
        want = ticket_signature(key.key_hash, instance, driver, expires)
        if not hmac.compare_digest(want, sig):
            raise refused
        inst = db.get(Instance, instance)
        if inst is None or inst.kind != "cache":
            raise refused
        if not _allow(key.id):
            raise HTTPException(429, "too many requests for this key", headers={"Retry-After": "1"})
        db.expunge(inst)
    if not _driver_allow(driver):
        raise HTTPException(429, "too many reports for this driver", headers={"Retry-After": "1"})
    return inst, driver


def _down(exc: Exception) -> HTTPException:
    return HTTPException(503, "the instance is not answering", headers={"Retry-After": "5"})


def _prune(r, now: float) -> None:
    """Drops up to PRUNE_BATCH drivers not heard from for STALE_SECONDS."""
    old = r.zrangebyscore(SEEN_KEY, "-inf", now - STALE_SECONDS, start=0, num=PRUNE_BATCH)
    if old:
        pipe = r.pipeline(transaction=False)
        pipe.zrem(GEO_KEY, *old)
        pipe.zrem(SEEN_KEY, *old)
        pipe.execute()


class Presence(BaseModel):
    online: bool
    lat: float | None = Field(default=None, ge=-85.05112878, le=85.05112878)
    lng: float | None = Field(default=None, ge=-180, le=180)


@router.post("/{instance}/presence", status_code=204)
def presence(instance: str, body: Presence, authorization: str = Header(default="")):
    """A driver's phone: where it is now (online), or that it stopped taking work."""
    inst, driver = _ticket_driver(instance, authorization)
    if body.online and (body.lat is None or body.lng is None or not
                        (math.isfinite(body.lat) and math.isfinite(body.lng))):
        raise HTTPException(422, "online needs lat and lng")
    try:
        r = _redis(inst)
        if body.online:
            if r.zscore(SEEN_KEY, driver) is None and r.zcard(SEEN_KEY) >= MAX_DRIVERS:
                _prune(r, time.time())
                if r.zcard(SEEN_KEY) >= MAX_DRIVERS:
                    raise HTTPException(507, "this instance holds the most drivers it may")
            pipe = r.pipeline(transaction=False)
            pipe.geoadd(GEO_KEY, (body.lng, body.lat, driver))
            pipe.zadd(SEEN_KEY, {driver: time.time()})
            pipe.execute()
        else:
            pipe = r.pipeline(transaction=False)
            pipe.zrem(GEO_KEY, driver)
            pipe.zrem(SEEN_KEY, driver)
            pipe.execute()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _down(exc) from exc
    return Response(status_code=204, headers=NO_STORE)


class Nearby(BaseModel):
    lat: float = Field(ge=-85.05112878, le=85.05112878)
    lng: float = Field(ge=-180, le=180)
    radius_km: float = Field(gt=0, le=500)
    max_age_s: int = Field(default=180, ge=5, le=STALE_SECONDS)
    limit: int = Field(default=500, ge=1, le=5000)


@router.post("/{instance}/nearby")
def nearby(instance: str, body: Nearby, authorization: str = Header(default="")):
    """The app's server: drivers heard from in the last max_age_s within radius_km, nearest first."""
    inst = _caller(instance, authorization)
    now = time.time()
    try:
        r = _redis(inst)
        _prune(r, now)
        found = r.geosearch(GEO_KEY, longitude=body.lng, latitude=body.lat, radius=body.radius_km, unit="km",
                            sort="ASC", count=body.limit, withdist=True)
        ids = [m[0] for m in found]
        seen = r.zmscore(SEEN_KEY, ids) if ids else []
    except Exception as exc:  # noqa: BLE001
        raise _down(exc) from exc
    out = []
    for (member, km), at in zip(found, seen):
        if at is not None and at >= now - body.max_age_s:
            out.append({"id": member.decode() if isinstance(member, bytes) else member,
                        "km": round(float(km), 3), "age_s": int(now - at)})
    return Response(_json({"drivers": out, "at": int(now)}), media_type="application/json", headers=NO_STORE)


@router.get("/{instance}/status")
def status(instance: str, authorization: str = Header(default="")):
    """The app's server (its key test): the instance answers, and how many drivers it holds."""
    inst = _caller(instance, authorization)
    now = time.time()
    try:
        r = _redis(inst)
        fresh = r.zcount(SEEN_KEY, now - 180, "+inf")
        held = r.zcard(SEEN_KEY)
    except Exception as exc:  # noqa: BLE001
        raise _down(exc) from exc
    return Response(_json({"ok": True, "drivers_recent": int(fresh), "drivers_held": int(held), "at": int(now)}),
                    media_type="application/json", headers=NO_STORE)


def _json(v) -> str:
    import json
    return json.dumps(v, separators=(",", ":"))

