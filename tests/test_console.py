"""End to end against real redis-server processes (process supervisor)."""
from __future__ import annotations

import os

import pytest
import redis

from tests.conftest import ADMIN


@pytest.fixture(scope="module")
def jobs(client):
    r = client.post("/admin/api/instances", json={"name": "jobs", "kind": "queue", "note": "BullMQ"}, headers=ADMIN)
    assert r.status_code == 201, r.text
    return r.json()


def test_health_and_pages(client):
    assert client.get("/health").json() == {"service": "get.redis", "status": "ok"}
    page = client.get("/admin")
    assert page.status_code == 200 and page.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert client.get("/guide").status_code == 200


def test_needs_sign_in(client):
    assert client.get("/admin/api/instances").status_code == 401
    assert client.get("/admin/api/instances", headers={"X-Admin-Token": "wrong" * 10}).status_code == 401


def test_queue_instance_works_and_is_locked_down(jobs):
    assert jobs["port"] == 16379 and jobs["policy"] == "noeviction"
    assert jobs["app_password"] in jobs["urls"]["local"] and "host.docker.internal" in jobs["urls"]["docker"]
    r = redis.from_url(jobs["urls"]["local"])
    r.set("bull:emails:1", '{"to":"a@b.c"}')
    assert r.get("bull:emails:1") == b'{"to":"a@b.c"}'
    assert r.config_get("maxmemory-policy") == {"maxmemory-policy": "noeviction"}  # BullMQ reads this
    assert r.config_get("appendonly") == {"appendonly": "yes"}
    for cmd in (("FLUSHALL",), ("FLUSHDB",), ("KEYS", "*"), ("CONFIG", "SET", "maxmemory", "1mb"), ("SHUTDOWN",), ("MONITOR",)):
        with pytest.raises(redis.exceptions.NoPermissionError):
            r.execute_command(*cmd)
    r.info()  # INFO stays allowed


def test_default_user_and_monitor_user(jobs):
    with pytest.raises(redis.exceptions.RedisError):
        redis.Redis(port=jobs["port"]).ping()  # no password: the default user is off
    m = redis.from_url(jobs["monitor_urls"]["local"])
    assert m.ping() and "used_memory" in m.info()
    with pytest.raises(redis.exceptions.NoPermissionError):
        m.set("x", "1")
    with pytest.raises(redis.exceptions.NoPermissionError):
        m.get("bull:emails:1")


def test_list_and_detail(client, jobs):
    r = client.get("/admin/api/instances", headers=ADMIN).json()
    item = next(i for i in r["items"] if i["name"] == "jobs")
    assert item["live"]["up"] and item["live"]["keys"] >= 1 and item["live"]["aof_enabled"]
    assert "<password>" in item["urls"]["local"]  # never the real one
    assert r["budget"]["budget_mb"] == 2048
    d = client.get("/admin/api/instances/jobs", headers=ADMIN).json()
    assert "maxmemory-policy noeviction" in d["conf"] and "appendonly yes" in d["conf"]
    assert jobs["app_password"] not in str(d)
    assert any(a["action"] == "instance.created" for a in d["audit"])


def test_validation_and_budget(client, jobs):
    bad = client.post("/admin/api/instances", json={"name": "Bad Name", "kind": "cache"}, headers=ADMIN)
    assert bad.status_code == 409
    assert client.post("/admin/api/instances", json={"name": "console", "kind": "cache"}, headers=ADMIN).status_code == 409
    assert client.post("/admin/api/instances", json={"name": "x2", "kind": "nope"}, headers=ADMIN).status_code == 409
    dup = client.post("/admin/api/instances", json={"name": "other", "kind": "cache", "port": jobs["port"]}, headers=ADMIN)
    assert dup.status_code == 409 and "port" in dup.json()["detail"]
    big = client.post("/admin/api/instances", json={"name": "huge", "kind": "cache", "maxmemory_mb": 4096}, headers=ADMIN)
    assert big.status_code == 409 and "budget" in big.json()["detail"]


def test_cache_profile_and_live_memory_change(client):
    r = client.post("/admin/api/instances", json={"name": "pages", "kind": "cache", "maxmemory_mb": 64}, headers=ADMIN)
    assert r.status_code == 201, r.text
    c = r.json()
    assert c["port"] == 16380
    app = redis.from_url(c["urls"]["local"])
    assert app.config_get("save") == {"save": ""} and app.config_get("appendonly") == {"appendonly": "no"}
    assert app.config_get("maxmemory-policy") == {"maxmemory-policy": "allkeys-lru"}
    ch = client.patch("/admin/api/instances/pages", json={"maxmemory_mb": 128, "note": "html"}, headers=ADMIN)
    assert ch.status_code == 200 and ch.json()["maxmemory_mb"] == 128
    assert app.config_get("maxmemory") == {"maxmemory": str(128 * 1024 * 1024)}


def test_rotate_password(client, jobs):
    r = client.post("/admin/api/instances/jobs/rotate/password", json={"which": "app"}, headers=ADMIN)
    assert r.status_code == 200
    new = r.json()
    assert redis.from_url(new["urls"]["local"]).ping()
    with pytest.raises(redis.exceptions.AuthenticationError):
        redis.from_url(jobs["urls"]["local"]).ping()
    jobs["urls"] = new["urls"]


def test_key_browser(client, jobs):
    r = redis.from_url(jobs["urls"]["local"])
    r.hset("user:1", mapping={"name": "Aisyah", "city": "KL"})
    r.rpush("bull:emails:wait", "1", "2", "3")
    r.zadd("scores", {"a": 1, "b": 2})
    r.xadd("events", {"type": "login"})
    r.set("bin", b"\xff\x00ok", ex=600)
    page = client.get("/admin/api/instances/jobs/keys", params={"db": 0, "match": "*"}, headers=ADMIN).json()
    by = {k["key"]: k for k in page["items"]}
    assert by["user:1"]["type"] == "hash" and by["bin"]["ttl_ms"] > 0
    h = client.get("/admin/api/instances/jobs/key", params={"db": 0, "id": by["user:1"]["id"]}, headers=ADMIN).json()
    assert ["name", "Aisyah"] in h["fields"]
    l = client.get("/admin/api/instances/jobs/key", params={"id": by["bull:emails:wait"]["id"]}, headers=ADMIN).json()
    assert l["items"] == ["1", "2", "3"] and l["length"] == 3
    z = client.get("/admin/api/instances/jobs/key", params={"id": by["scores"]["id"]}, headers=ADMIN).json()
    assert z["scored"][0] == ["a", 1.0]
    s = client.get("/admin/api/instances/jobs/key", params={"id": by["events"]["id"]}, headers=ADMIN).json()
    assert s["entries"][0][1] == {"type": "login"}
    b = client.get("/admin/api/instances/jobs/key", params={"id": by["bin"]["id"]}, headers=ADMIN).json()
    assert b["value"] == "\\xff\x00ok"  # invalid UTF-8 is escaped, the rest kept
    only = client.get("/admin/api/instances/jobs/keys", params={"match": "bull:*"}, headers=ADMIN).json()
    assert {k["key"] for k in only["items"]} == {"bull:emails:1", "bull:emails:wait"}
    d = client.delete("/admin/api/instances/jobs/key", params={"id": by["scores"]["id"]}, headers=ADMIN)
    assert d.json() == {"deleted": 1} and not r.exists("scores")
    assert client.get("/admin/api/instances/jobs/keys", params={"db": 16}, headers=ADMIN).status_code == 422


def test_stop_start_restart_keeps_data(client, jobs):
    r = redis.from_url(jobs["urls"]["local"])
    r.set("durable", "yes")
    assert client.post("/admin/api/instances/jobs/stop", headers=ADMIN).status_code == 200
    item = client.get("/admin/api/instances/jobs", headers=ADMIN).json()
    assert not item["enabled"] and not item["live"]["up"]
    assert client.post("/admin/api/instances/jobs/start", headers=ADMIN).status_code == 200
    assert redis.from_url(jobs["urls"]["local"]).get("durable") == b"yes"  # AOF brought it back
    assert client.post("/admin/api/instances/jobs/restart", headers=ADMIN).status_code == 200
    assert redis.from_url(jobs["urls"]["local"]).get("durable") == b"yes"


def test_doctor(client, jobs):
    checks = client.get("/admin/api/doctor", headers=ADMIN).json()["checks"]
    by = {c["name"]: c for c in checks}
    assert by["redis-server"]["ok"] and by["jobs"]["ok"] and by["Memory budget"]["ok"]


def test_users_roles_and_sign_in(client):
    assert client.post("/admin/api/admins", json={"username": "owner1", "password": "correct horse 1", "role": "owner"},
                       headers=ADMIN).status_code == 201
    assert client.post("/admin/api/admins", json={"username": "viewer1", "password": "viewer pass 1", "role": "viewer"},
                       headers=ADMIN).status_code == 201
    assert client.post("/admin/session/login", json={"username": "viewer1", "password": "wrong"}).status_code == 401
    ok = client.post("/admin/session/login", json={"username": "viewer1", "password": "viewer pass 1"})
    assert ok.status_code == 200
    me = client.get("/admin/session/me").json()
    assert me["username"] == "viewer1" and "keys.view" not in me["permissions"]
    assert client.get("/admin/api/instances").status_code == 200
    assert client.get("/admin/api/instances/jobs/keys").status_code == 403  # viewers never see values
    assert client.post("/admin/api/instances/jobs/stop").status_code == 403
    assert client.post("/admin/api/instances", json={"name": "nope", "kind": "cache"}).status_code == 403
    assert client.post("/admin/session/password", json={"current": "viewer pass 1", "new": "viewer pass 2"}).status_code == 200
    client.post("/admin/session/logout")
    client.cookies.clear()
    assert client.get("/admin/api/instances").status_code == 401
    # the last owner cannot be removed or demoted
    assert client.delete("/admin/api/admins/owner1", headers=ADMIN).status_code == 409
    assert client.post("/admin/api/admins", json={"username": "owner1", "role": "viewer"}, headers=ADMIN).status_code == 409


def test_login_throttle(client):
    for _ in range(5):
        client.post("/admin/session/login", json={"username": "nobody", "password": "x"})
    assert client.post("/admin/session/login", json={"username": "nobody", "password": "x"}).status_code == 429


def test_audit(client):
    items = client.get("/admin/api/audit", headers=ADMIN).json()["items"]
    actions = {a["action"] for a in items}
    assert {"instance.created", "credentials.rotated_app", "key.viewed", "key.deleted", "instance.stopped",
            "admin.login", "admin.login_failed"} <= actions


def test_delete_keeps_data_unless_erased(client):
    assert client.delete("/admin/api/instances/pages", params={"confirm": "wrong"}, headers=ADMIN).status_code == 422
    r = client.delete("/admin/api/instances/pages", params={"confirm": "pages"}, headers=ADMIN)
    assert r.status_code == 200 and "deleted" in r.json()["data_kept_in"]
    assert os.path.isdir(r.json()["data_kept_in"])
    assert client.get("/admin/api/instances/pages", headers=ADMIN).status_code == 404
    again = client.post("/admin/api/instances", json={"name": "pages", "kind": "cache", "maxmemory_mb": 32}, headers=ADMIN)
    assert again.status_code == 201  # name and port are free again
    r = client.delete("/admin/api/instances/pages", params={"confirm": "pages", "erase_data": True}, headers=ADMIN)
    assert r.json()["data_kept_in"] is None


def test_files_hold_no_plain_passwords(jobs):
    from app.instances import paths
    acl = paths("jobs")["acl"].read_text()
    assert "user default off" in acl and "#" in acl
    assert jobs["app_password"] not in acl and jobs["monitor_password"] not in acl
    assert oct(paths("jobs")["acl"].stat().st_mode)[-3:] == "600"


def test_cli(client):  # noqa: ARG001 - the console's database is ready
    from app import cli
    assert cli.main(["add", "cli-app", "session", "--memory", "32"]) == 0
    assert cli.main(["list"]) == 0
    assert cli.main(["add", "cli-app", "session"]) == 1  # exists
    assert cli.main(["remove", "cli-app", "--erase-data"]) == 0
