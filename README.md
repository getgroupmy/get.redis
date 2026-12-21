# get.redis

Self-hosted Redis for **get-ride**, **get.ekyc** and every other app on the Mac mini, with a web
console at **https://redis.getcdn.link**. No containers: each app gets its own `redis-server`
(Homebrew) that runs as a macOS startup service, with its own port, password, memory limit and data.

## What you get

| | |
|---|---|
| **One instance per app** | Its own port, ACL user and data folder. One app can't read, evict or wipe another app's keys |
| **Three types** | `cache` (evicts least-recently-used keys, nothing on disk), `queue` (never evicts, append-only file + snapshots, for BullMQ / Sidekiq / Celery), `session` (evicts only keys with an expiry, durable) |
| **Locked-down users** | No default user. The app's user can't `FLUSHALL`, `KEYS`, `CONFIG SET`, `SHUTDOWN` or `MONITOR`. A read-only `monitor` user for redis_exporter |
| **Passwords shown once** | Stored only as SHA-256 hashes (as in Redis' ACL file). Lost? Make a new one in one click |
| **Console** | Sign-in with username and password (or the admin token) and roles: owner / admin / developer / viewer. Live memory, keys, clients, ops/s, hit rate and persistence status. Start, stop, restart, change memory live, new passwords, delete (data kept unless you erase it). Key browser (SCAN, never KEYS), slow log, server log, config, audit trail, health checks, one-tap update and changelog |
| **Survives reboots** | Every instance and the console are LaunchDaemons: they start at boot before anyone logs in, and macOS restarts them if they stop |
| **Never public** | Redis listens on 127.0.0.1 (and, per instance, Tailscale if you want). Only the console goes through the Cloudflare tunnel |

## Quick start (Mac mini)

```bash
brew install redis
```

```bash
brew pin redis
```

Pinning stops `brew upgrade` from changing the Redis version under running apps. Don't run
`brew services start redis`: get.redis runs Redis itself.

```bash
cd ~ && git clone https://github.com/getgroupmy/get.redis.git && cd get.redis
```

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

```bash
cp .env.example .env
```

Put two secrets in `.env`:

```bash
openssl rand -hex 32      # GETREDIS_ADMIN_TOKEN
```

```bash
openssl rand -base64 32   # GETREDIS_SECRET_KEY
```

Then install the services (asks for your Mac password once):

```bash
./scripts/install_service.sh
```

Open `http://localhost:8095/admin` on the Mac mini, choose **Use admin token instead**, paste
`GETREDIS_ADMIN_TOKEN`, and create your own user under **Admins** with the role **owner**. From then
on, sign in with your username and password. Or create the first owner from the terminal:

```bash
.venv/bin/python -m app.cli owner kabeer
```

## redis.getcdn.link (Cloudflare tunnel)

The console listens on `127.0.0.1:8095`. The simplest way to publish it is the tunnel that
already serves get.ekyc: in Cloudflare **Zero Trust → Networks → Tunnels →** that tunnel **→
Public hostnames → Add**, set `redis.getcdn.link` → `http://localhost:8095`. If you want a separate
tunnel instead, `install_service.sh` asks for its token and installs it as a service, as get.ekyc does.

Put a **Cloudflare Access** app on the console path only: `redis.getcdn.link/admin` (it covers
everything under `/admin`, and `/` redirects there). The console has its own sign-in, rate limits
and audit trail, but it can read every key, so it is worth a second lock. On the Mac mini this is
the Access app "get.redis console" with the "GET.route admins" policy, like the get.sms and
get.image consoles.

Do **not** put Access on the whole hostname. These paths must stay outside it, because callers
that cannot sign in to Access use them, each with its own credential:

| Path | Called by | Credential |
|---|---|---|
| `/cache/v1/...` | apps' cloud functions (get.ride's Supabase functions) | `grc_` cache API key |
| `/live/v1/...` | get.ride's server, and drivers' phones | `grc_` key, or a signed `glt_` ticket |
| `/health` | the installer and monitoring | none, says only ok or degraded |
| `/guide` | developers connecting an app | none, holds no secrets |

Locking `/cache/v1` or `/live/v1` behind Access makes every call return Access's sign-in redirect,
so get.ride silently loses its cache and live driver locations.

## Adding an app

In the console: **Instances → New instance**, pick the type, create. Or in the terminal:

```bash
./scripts/add-app.sh getride queue
```

```bash
./scripts/add-app.sh getride-cache cache 512
```

The password is printed **once**, as ready connection strings:

| App runs | REDIS_URL |
|---|---|
| natively on the Mac mini | `redis://getride:PASSWORD@127.0.0.1:6379/0` |
| in Docker / OrbStack on the Mac mini | `redis://getride:PASSWORD@host.docker.internal:6379/0` |
| elsewhere in the tailnet (Tailscale on for that instance) | `redis://getride:PASSWORD@100.x.y.z:6379/0` |

### Apps that cannot reach Redis (cloud functions): the cache API

A cache instance can also be used over HTTPS through the console's tunnel, for apps such as
Supabase functions that run in the cloud. Make a key (shown once) in the console (instance →
**Cache API keys → New key**) or in the terminal:

```bash
.venv/bin/python -m app.cli apikey getride-cache --label getride
```

Then, with `Authorization: Bearer grc_...`:

| Request | Does |
|---|---|
| `GET /cache/v1/<instance>/<key>` | the value (200, `X-Cache-TTL` seconds left) or 404 |
| `PUT /cache/v1/<instance>/<key>?ttl=<seconds>` | stores the body (at most 512 KB, ttl at most 30 days) |
| `DELETE /cache/v1/<instance>/<key>` | removes it |

Keys are 1-200 of `A-Z a-z 0-9 : . _ -`, stored under `api:` in the instance. Only cache
instances, one key at a time, every value expires, 200 requests a second per key
(`GETREDIS_API_MAX_VALUE_KB`, `GETREDIS_API_MAX_TTL_SECONDS`, `GETREDIS_API_RATE_PER_SECOND`).
Treat it as a cache: if the Mac mini is off, the app must carry on without it.

### Live locations (drivers near a pickup): the live API

The same cache instance and key also serve `/live/v1/<instance>`, for an app whose drivers report
where they are every few seconds and whose server asks who is near a pickup (GET.ride's dispatch).
Use an instance of its own for it (for example `getride-live`, cache, 64 MB), not the app's cache.

| Request | Who | Does |
|---|---|---|
| `POST /live/v1/<instance>/presence` `{"online": true, "lat": .., "lng": ..}` | a driver's phone, `Bearer glt_...` ticket | keeps where the driver is now; `{"online": false}` removes them |
| `POST /live/v1/<instance>/nearby` `{"lat", "lng", "radius_km", "max_age_s"?, "limit"?}` | the app's server, `Bearer grc_...` | drivers heard from in the last `max_age_s` (180) within the radius, nearest first: `{"drivers": [{"id", "km", "age_s"}]}` |
| `GET /live/v1/<instance>/status` | the app's server, `Bearer grc_...` | answers, with how many drivers it holds (the app's key test) |

A phone never holds the key. The app's server signs a ticket for one driver, for at most 15
minutes: `glt_<ref>.<expiry>.<driver uuid>.<signature>`, where `ref` is the first 16 characters of
the hex SHA-256 of the key and the signature is the hex HMAC-SHA256 of
`<instance>|<ref>|<driver uuid>|<expiry>` keyed with that hex SHA-256 (what this console keeps of
the key, so it can check tickets without the key). Revoking the key ends its tickets. Positions
live under `api:live:` and are dropped after 10 minutes without news; a driver may report about
once a second. Treat it as a faster copy: the app's database stays the record of who is online.

The connection guide at `/guide` has snippets for ioredis, BullMQ, node-redis, redis-py, Celery,
Django, Sidekiq and Laravel.

Other terminal commands:

```bash
.venv/bin/python -m app.cli list
```

```bash
.venv/bin/python -m app.cli rotate getride
```

```bash
.venv/bin/python -m app.cli restart getride
```

```bash
.venv/bin/python -m app.cli remove getride
```

## Roles

| Role | Can |
|---|---|
| owner | everything, including console users and updates |
| admin | everything except console users and updates |
| developer | create, start, stop and restart instances, make new passwords, browse keys; can't delete |
| viewer | see instances and health, read the audit trail; no key contents |

## Where things are

| | |
|---|---|
| Instance config (written by the console, don't edit) | `data/instances/<name>/redis.conf`, `users.acl` |
| Redis data (RDB / AOF) | `data/redis/<name>/` |
| Deleted instances' data | `data/deleted/<name>-<time>/` |
| Logs | `data/logs/<name>.log` (Redis), `data/logs/<name>.launchd.log` (start-up errors), `server.log` (console) |
| Console database | `data/get-redis.db` (instances, users, audit trail; passwords only as hashes) |

Back up `data/` (Time Machine is fine: RDB snapshots are written whole and renamed into place, and
a copied AOF that ends mid-write is repaired on load because `aof-load-truncated` is on by default), and
keep `.env` somewhere safe as well. Without `GETREDIS_SECRET_KEY` the console can't sign in to
running instances until they are restarted.

## Services

- Console: `sudo launchctl kickstart -k system/my.getride.redis`
- An instance: `sudo launchctl kickstart -k system/my.getride.redis.<name>` (or Restart in the console)
- Remove all services (data is kept): `./scripts/install_service.sh --uninstall`

`install_service.sh` also installs a small root-owned helper, `/usr/local/libexec/get-redis-launchd`,
that your user may run with sudo without a password. It only loads and unloads
`my.getride.redis.<name>` services, which always run as you, never as root, with the redis-server
path and data folder fixed at install time. The console uses it to start and stop instances.
The script also sets the Mac to restart after a power failure and never sleep. With FileVault on,
a reboot waits at the login screen for your password before anything starts.

## Updating

Owners update from the console: **System → Check for updates → Update now**. It pulls the branch
(fast-forward only), installs requirements if they changed, checks the new version starts (rolls
back if not) and restarts the console. Redis instances keep running throughout. Updates made from
the terminal (`git pull` then restart the console) are recorded in the changelog too.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
```

```bash
.venv/bin/python -m pytest -q
```

The tests start real `redis-server` processes on ports 16379+ (`GETREDIS_SUPERVISOR=process`).
On Linux or without the helper, the console starts instances itself the same way.
