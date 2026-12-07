"""The live locations API (/live/v1): tickets, presence, nearby, status, limits."""
import time
import uuid

import pytest

from app.live_api import GEO_KEY, SEEN_KEY, make_ticket

from .conftest import ADMIN

# Made-up places: a pickup in Kuala Lumpur, a driver 1 km away, one 30 km away.
KL = (3.1390, 101.6869)
NEAR = (3.1480, 101.6869)
FAR = (3.4100, 101.6869)


@pytest.fixture(scope="module")
def live(client):
    r = client.post("/admin/api/instances", json={"name": "apilive", "kind": "cache", "maxmemory_mb": 32},
                    headers=ADMIN)
    assert r.status_code == 201, r.text
    k = client.post("/admin/api/instances/apilive/api-keys", json={"label": "getride live"}, headers=ADMIN)
    assert k.status_code == 201, k.text
    assert k.json()["live_url"].endswith("/live/v1/apilive")
    return {"key": k.json()["key"], "id": k.json()["id"]}


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _ticket(live, driver, expires=None, instance="apilive", key=None):
    return make_ticket(key or live["key"], instance, driver, expires or int(time.time()) + 300)


def _report(client, live, driver, at, online=True):
    body = {"online": online} if at is None else {"online": online, "lat": at[0], "lng": at[1]}
    return client.post("/live/v1/apilive/presence", json=body, headers=_h(_ticket(live, driver)))


def _nearby(client, live, radius_km=5, **kw):
    return client.post("/live/v1/apilive/nearby", json={"lat": KL[0], "lng": KL[1], "radius_km": radius_km, **kw},
                       headers=_h(live["key"]))


def test_presence_then_nearby_finds_only_the_close_driver(client, live):
    near, far = str(uuid.uuid4()), str(uuid.uuid4())
    assert _report(client, live, near, NEAR).status_code == 204
    assert _report(client, live, far, FAR).status_code == 204
    r = _nearby(client, live)
    assert r.status_code == 200, r.text
    ids = [d["id"] for d in r.json()["drivers"]]
    assert near in ids and far not in ids
    d = next(d for d in r.json()["drivers"] if d["id"] == near)
    assert 0.9 < d["km"] < 1.1 and d["age_s"] <= 5
    assert r.headers["cache-control"] == "no-store"
    # Wider: both, nearest first.
    ids = [d["id"] for d in _nearby(client, live, radius_km=50).json()["drivers"]]
    assert ids.index(near) < ids.index(far)


def test_offline_removes_the_driver(client, live):
    d = str(uuid.uuid4())
    _report(client, live, d, NEAR)
    assert _report(client, live, d, None, online=False).status_code == 204
    assert d not in [x["id"] for x in _nearby(client, live).json()["drivers"]]


def test_old_positions_are_not_answered_and_are_pruned(client, live):
    from app.db import Instance, session_scope
    from app.instances import client as rclient
    d = str(uuid.uuid4())
    _report(client, live, d, NEAR)
    with session_scope() as db:
        r = rclient(db.get(Instance, "apilive"))
        r.zadd(SEEN_KEY, {d: time.time() - 200})
    assert d not in [x["id"] for x in _nearby(client, live).json()["drivers"]]  # older than 180 s
    assert d in [x["id"] for x in _nearby(client, live, max_age_s=300).json()["drivers"]]
    with session_scope() as db:
        r = rclient(db.get(Instance, "apilive"))
        r.zadd(SEEN_KEY, {d: time.time() - 700})
    _nearby(client, live)
    with session_scope() as db:
        r = rclient(db.get(Instance, "apilive"))
        assert r.zscore(SEEN_KEY, d) is None and r.geopos(GEO_KEY, d) == [None]


def test_tickets_are_checked(client, live):
    d = str(uuid.uuid4())
    body = {"online": True, "lat": NEAR[0], "lng": NEAR[1]}
    url = "/live/v1/apilive/presence"
    assert client.post(url, json=body).status_code == 401
    # The cache API key itself is not a ticket.
    assert client.post(url, json=body, headers=_h(live["key"])).status_code == 401
    # Expired, too far ahead, another instance's, another key's, tampered.
    assert client.post(url, json=body, headers=_h(_ticket(live, d, int(time.time()) - 1))).status_code == 401
    assert client.post(url, json=body, headers=_h(_ticket(live, d, int(time.time()) + 3600))).status_code == 401
    assert client.post(url, json=body, headers=_h(_ticket(live, d, instance="other"))).status_code == 401
    assert client.post(url, json=body, headers=_h(_ticket(live, d, key="grc_" + "x" * 43))).status_code == 401
    good = _ticket(live, d)
    other = str(uuid.uuid4())
    assert client.post(url, json=body, headers=_h(good.replace(d, other))).status_code == 401
    assert client.post(url, json=body, headers=_h(good)).status_code == 204
    # A phone's ticket cannot ask who is nearby.
    r = client.post("/live/v1/apilive/nearby", json={"lat": 3.1, "lng": 101.6, "radius_km": 5}, headers=_h(good))
    assert r.status_code == 401


def test_limits(client, live):
    d = str(uuid.uuid4())
    t = _h(_ticket(live, d))
    url = "/live/v1/apilive/presence"
    assert client.post(url, json={"online": True}, headers=t).status_code == 422  # online needs a position
    assert client.post(url, json={"online": True, "lat": 91, "lng": 0}, headers=t).status_code == 422
    assert _nearby(client, live, radius_km=0).status_code == 422
    assert _nearby(client, live, radius_km=10_000).status_code == 422
    # A driver may report about once a second, with a small burst.
    codes = [client.post(url, json={"online": True, "lat": NEAR[0], "lng": NEAR[1]}, headers=t).status_code
             for _ in range(8)]
    assert 429 in codes and codes[0] == 204


def test_status(client, live):
    r = client.get("/live/v1/apilive/status", headers=_h(live["key"]))
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["drivers_held"] >= 1
    assert client.get("/live/v1/apilive/status").status_code == 401


def test_revoking_the_key_ends_its_tickets(client, live):
    k2 = client.post("/admin/api/instances/apilive/api-keys", json={"label": "spare"}, headers=ADMIN).json()
    d = str(uuid.uuid4())
    t = _h(make_ticket(k2["key"], "apilive", d, int(time.time()) + 300))
    body = {"online": True, "lat": NEAR[0], "lng": NEAR[1]}
    assert client.post("/live/v1/apilive/presence", json=body, headers=t).status_code == 204
    client.delete(f"/admin/api/instances/apilive/api-keys/{k2['id']}", headers=ADMIN)
    assert client.post("/live/v1/apilive/presence", json=body, headers=t).status_code == 401


def test_the_app_never_reaches_other_keys(client, live):
    from app.db import Instance, session_scope
    from app.instances import client as rclient
    with session_scope() as db:
        r = rclient(db.get(Instance, "apilive"))
        keys = {k.decode() for k in r.scan_iter(match="*", count=100)}
    assert keys <= {GEO_KEY, SEEN_KEY} | {k for k in keys if k.startswith("api:")}
