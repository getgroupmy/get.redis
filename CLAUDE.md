# CLAUDE.md: get.redis

Self-hosted Redis for every app on the Apple Silicon Mac mini, **without containers**. Each app
gets its own `redis-server` (Homebrew) running as a macOS LaunchDaemon, managed from a web
console (`app/`, FastAPI) served at https://redis.getcdn.link through a Cloudflare tunnel. The
setup follows get.ekyc: native service via `scripts/install_service.sh`, username/password
sign-in with roles, audit trail, one-tap update with a changelog.

## Layout

```text
app/
  config.py        GETREDIS_* settings (.env)
  instances.py     profiles, redis.conf + users.acl rendering, create/start/stop/rotate/delete
  supervisor.py    launchd (macOS service per instance, via the root helper) | process (dev, Linux, tests)
  inspect.py       INFO summary, slow log, clients, SCAN key browser
  cache_api.py     cache API (/cache/v1) for cloud functions
  live_api.py      live locations API (/live/v1): drivers' positions, who is nearby
  routers/         admin API (/admin/api) and sign-in (/admin/session)
  static/          admin.html (console), guide.html (connection guide)
  cli.py           python -m app.cli add|list|rotate|start|stop|restart|remove|owner
  system.py        update from the console + changelog (copied from get.ekyc)
scripts/
  install_service.sh   console + helper + optional tunnel as startup services (run once, asks sudo)
  launchd-helper.sh    template of /usr/local/libexec/get-redis-launchd (root-owned)
  add-app.sh           terminal shortcut for `app.cli add`
data/              (gitignored) get-redis.db, instances/<name>/{redis.conf,users.acl}, redis/<name>/, logs/
tests/             pytest against real redis-server processes
```

## Rules

### Isolation and ports
- One instance per app or workload. Never put two apps in one instance, never put jobs in a cache.
- Instance names: `^[a-z][a-z0-9_-]{1,30}$`, not `default console monitor deleted admin root`.
  The name is also the app's ACL user and the launchd label `my.getride.redis.<name>`.
- Ports start at `GETREDIS_PORT_START` (6379) and go up; `next_port()` skips ports used by an
  instance or by anything else listening on 127.0.0.1.

### Network
- Redis binds `127.0.0.1 -::1`, plus `-<GETREDIS_TAILSCALE_IP>` only for instances with
  Tailscale on (the `-` makes the address optional, so a Tailscale outage cannot stop Redis).
  Never `0.0.0.0`. `protected-mode yes`.
- Only the console goes through the Cloudflare tunnel. Redis ports are never published.
- The console also serves the cache API (`app/cache_api.py`, `/cache/v1/<instance>/<key>`) for apps
  that cannot reach Redis, such as cloud functions. Keep it this small: cache instances only;
  GET, SET with an expiry, DEL of one key under `api:`; no raw commands, SCAN or FLUSH; a value
  limit, a TTL limit and a per-key rate limit. Its keys (`grc_...`) belong to one instance, are
  shown once and kept only as SHA-256 hashes; creating and revoking them is audited, each
  request is not.
- The same keys serve the live locations API (`app/live_api.py`, `/live/v1/<instance>`): presence
  from drivers' phones with a short ticket the app's server signs (HMAC keyed with the key's
  SHA-256, at most 15 minutes, never the key itself), nearby and status with the key. Keep it to
  the two `api:live:` keys (GEO set + last-seen sorted set), positions dropped after 10 minutes,
  a per-driver and a per-key rate limit. It is a faster copy, never the app's only record.
- The console listens on 127.0.0.1:8095 and is internet-facing through the tunnel: keep the
  sign-in throttle, `SameSite=Strict` cookie, CSP / `X-Frame-Options: DENY` headers.
- Cloudflare Access covers `redis.getcdn.link/admin` only. Never extend it to the whole hostname:
  `/cache/v1` and `/live/v1` are called by cloud functions and drivers' phones that cannot sign in
  to Access, and `/health` and `/guide` are public by design.

### Workload profiles (`instances.PROFILES`)
| Type | maxmemory-policy | Persistence |
|---|---|---|
| cache | `allkeys-lru` | `save ""`, `appendonly no` |
| queue (BullMQ, Sidekiq, Celery) | `noeviction` | AOF `everysec` + RDB snapshots, `aof-use-rdb-preamble yes` |
| session / auth | `volatile-lru` | AOF `everysec` + RDB snapshots |

Every instance has an explicit `maxmemory`. The sum over all instances must stay within
`GETREDIS_MEMORY_BUDGET_MB` (default 75% of RAM: headroom for fork/copy-on-write while saving).

### Access control (ACLs, never `requirepass`)
`users.acl` per instance, written from the database:
- `default`: off.
- `<name>` (the app): `+@all` minus `FLUSHALL FLUSHDB KEYS CONFIG (except CONFIG GET) DEBUG SHUTDOWN
  MONITOR ACL MODULE SAVE BGSAVE BGREWRITEAOF REPLICAOF/SLAVEOF FAILOVER SYNC PSYNC SWAPDB CLIENT KILL
  CLIENT PAUSE`. `INFO` and `CONFIG GET` stay allowed: BullMQ and Sidekiq read the eviction policy.
  Do not switch to `-@dangerous`; it blocks `INFO` and breaks those clients.
- `monitor`: read only, what redis_exporter needs (`+info +ping +config|get +client|list +slowlog|get …`).
- `console`: `+@all`, used only by this console. Its password is
  `HMAC-SHA256(GETREDIS_SECRET_KEY, "console|<name>")`, derived and never stored.

App and monitor passwords: `secrets.token_hex(32)` (URL-safe), shown once, stored only as the
SHA-256 hash the ACL file uses. They can be replaced (`rotate`), never recovered.

### Configuration
- The database is the source of truth. `redis.conf` and `users.acl` are rendered from it at every
  console start and every change. Never edit them by hand, and do not use `CONFIG REWRITE`.
- Live changes: `CONFIG SET` (memory) or `ACL LOAD` (passwords), then rewrite the files so
  restarts keep them. Bind or persistence changes need a restart, which the console does.

### Guardrails
- Never `KEYS *`: the key browser uses `SCAN` with `COUNT`, bounded in time, values previewed in
  bounded pieces (`GETRANGE`, `LRANGE 0 99`, `HSCAN`, `SSCAN`, `XREVRANGE COUNT 50`).
- Never `DEBUG` on a live instance; use `MEMORY USAGE` and `OBJECT ENCODING`.
- Never write a real password into a committed file, a log or the audit trail. Use `.env`.
- Deleting an instance moves its data to `data/deleted/<name>-<time>` unless erase is chosen.
- Every change, password rotation, key view or deletion and sign-in goes to `audit_log`.

## Adding an app (what Claude should do when asked)
1. `./scripts/add-app.sh <name> <cache|queue|session> [memory_mb]` on the Mac mini, or
   **Instances → New instance** in the console. Both print the password once.
2. Give the app its `REDIS_URL`:
   - native on the Mac: `redis://<name>:<password>@127.0.0.1:<port>/0`
   - Docker/OrbStack on the Mac: `redis://<name>:<password>@host.docker.internal:<port>/0`
   - tailnet (Tailscale on): `redis://<name>:<password>@<GETREDIS_TAILSCALE_IP>:<port>/0`
3. Never commit the password; it goes in the app's own `.env`.

## Verification checklist (before calling infra work done)
1. `.venv/bin/python -m pytest -q` passes (it starts real redis-server processes).
2. Console **System → Health checks** all green: redis-server found, launchd helper present,
   budget respected, each instance up with the expected policy and AOF state.
3. A changed config starts: restart the instance from the console and check it answers.
4. macOS has no `vm.overcommit_memory` / Transparent Huge Pages settings; those Linux checks do not apply here.

## Development
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
GETREDIS_SUPERVISOR=process .venv/bin/uvicorn app.main:app --port 8095   # needs .env
```
