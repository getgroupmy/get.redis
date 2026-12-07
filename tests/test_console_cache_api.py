"""The cache API (/cache/v1): keys, scope, limits, and that it reaches only "api:" keys."""
import pytest

from .conftest import ADMIN


@pytest.fixture(scope="module")
def cache(client):
    r = client.post("/admin/api/instances", json={"name": "apicache", "kind": "cache", "maxmemory_mb": 32},
                    headers=ADMIN)
    assert r.status_code == 201, r.text
    k = client.post("/admin/api/instances/apicache/api-keys", json={"label": "getride"}, headers=ADMIN)
    assert k.status_code == 201, k.text
    return {"key": k.json()["key"], "id": k.json()["id"], "url": k.json()["url"]}


def _h(key):
    return {"Authorization": f"Bearer {key}"}


def test_put_get_delete(client, cache):
    h = _h(cache["key"])
    assert cache["url"].endswith("/cache/v1/apicache/")
    assert client.put("/cache/v1/apicache/doc:abc", content=b'{"plate":"TST1234"}', params={"ttl": 60},
                      headers=h).status_code == 204
    r = client.get("/cache/v1/apicache/doc:abc", headers=h)
    assert r.status_code == 200 and r.content == b'{"plate":"TST1234"}'
    assert 0 < int(r.headers["x-cache-ttl"]) <= 60
    assert r.headers["cache-control"] == "no-store"
    assert client.delete("/cache/v1/apicache/doc:abc", headers=h).json() == {"deleted": 1}
    assert client.get("/cache/v1/apicache/doc:abc", headers=h).status_code == 404


def test_values_live_under_api_prefix(client, cache):
    from app.db import Instance, session_scope
    from app.instances import client as rclient
    client.put("/cache/v1/apicache/k1", content=b"v", params={"ttl": 60}, headers=_h(cache["key"]))
    with session_scope() as db:
        inst = db.get(Instance, "apicache")
        r = rclient(inst)
        assert r.get("api:k1") == b"v" and r.get("k1") is None
        r.set("native", b"x")  # what an app writes natively is out of reach
    assert client.get("/cache/v1/apicache/..%2Fnative", headers=_h(cache["key"])).status_code in (404, 422)


def test_needs_a_key_for_this_instance(client, cache):
    assert client.get("/cache/v1/apicache/x").status_code == 401
    assert client.get("/cache/v1/apicache/x", headers=_h("grc_wrong")).status_code == 401
    assert client.get("/cache/v1/apicache/x", headers={"Authorization": "Bearer something"}).status_code == 401
    # Another instance's name with this key: refused the same way.
    assert client.get("/cache/v1/jobs/x", headers=_h(cache["key"])).status_code == 401


def test_limits(client, cache):
    h = _h(cache["key"])
    assert client.put("/cache/v1/apicache/k", content=b"v", headers=h).status_code == 422  # ttl required
    assert client.put("/cache/v1/apicache/k", content=b"v", params={"ttl": 0}, headers=h).status_code == 422
    assert client.put("/cache/v1/apicache/k", content=b"v", params={"ttl": 10 ** 9}, headers=h).status_code == 422
    assert client.put("/cache/v1/apicache/bad key", content=b"v", params={"ttl": 5}, headers=h).status_code == 422
    big = b"x" * (512 * 1024 + 1)
    assert client.put("/cache/v1/apicache/k", content=big, params={"ttl": 5}, headers=h).status_code == 413


def test_cache_instances_only(client):
    client.post("/admin/api/instances", json={"name": "apiq", "kind": "queue", "maxmemory_mb": 32}, headers=ADMIN)
    r = client.post("/admin/api/instances/apiq/api-keys", json={"label": "x"}, headers=ADMIN)
    assert r.status_code == 409


def test_list_never_shows_the_key_and_revoke_stops_it(client, cache):
    rows = client.get("/admin/api/instances/apicache/api-keys", headers=ADMIN).json()
    row = next(r for r in rows if r["id"] == cache["id"])
    assert "key" not in row and cache["key"].startswith(row["hint"])
    k2 = client.post("/admin/api/instances/apicache/api-keys", json={"label": "spare"}, headers=ADMIN).json()
    assert client.get("/cache/v1/apicache/x", headers=_h(k2["key"])).status_code == 404
    out = client.delete(f"/admin/api/instances/apicache/api-keys/{k2['id']}", headers=ADMIN).json()
    assert out["revoked_at"]
    assert client.get("/cache/v1/apicache/x", headers=_h(k2["key"])).status_code == 401
    audit = client.get("/admin/api/audit", params={"instance": "apicache"}, headers=ADMIN).json()
    text = str(audit)
    assert "apikey.created" in text and "apikey.revoked" in text and k2["key"] not in text


def test_rate_limit(client, cache, monkeypatch):
    from app import cache_api
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "api_rate_per_second", 1)
    cache_api._buckets.clear()
    codes = [client.get("/cache/v1/apicache/x", headers=_h(cache["key"])).status_code for _ in range(5)]
    assert 429 in codes
    cache_api._buckets.clear()
