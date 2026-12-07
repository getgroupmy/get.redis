"""Terminal commands (the console does the same from the browser).

  python -m app.cli add <name> <cache|queue|session> [--memory MB] [--port N] [--tailscale] [--note TEXT]
  python -m app.cli list
  python -m app.cli rotate <name> [app|monitor]
  python -m app.cli start|stop|restart <name>
  python -m app.cli remove <name> [--erase-data]
  python -m app.cli owner <username>          create (or reset) an owner for the console
  python -m app.cli apikey <name> [--label TEXT]   a cache API key for a cache instance (shown once)
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys

from sqlalchemy import select

from . import cache_api, inspect, instances
from .db import AdminUser, Instance, audit, init_db, session_scope

ACTOR = "cli:" + (os.environ.get("USER") or "terminal")


def _urls(title: str, urls: dict[str, str]) -> None:
    print(title)
    for k, v in urls.items():
        print(f"  {k:<10} {v}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="get-redis")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("name")
    a.add_argument("kind", choices=list(instances.PROFILES))
    a.add_argument("--memory", type=int)
    a.add_argument("--port", type=int)
    a.add_argument("--tailscale", action="store_true")
    a.add_argument("--note", default="")
    sub.add_parser("list")
    r = sub.add_parser("rotate")
    r.add_argument("name")
    r.add_argument("which", nargs="?", default="app", choices=["app", "monitor"])
    for c in ("start", "stop", "restart"):
        sub.add_parser(c).add_argument("name")
    d = sub.add_parser("remove")
    d.add_argument("name")
    d.add_argument("--erase-data", action="store_true")
    o = sub.add_parser("owner")
    o.add_argument("username")
    k = sub.add_parser("apikey")
    k.add_argument("name")
    k.add_argument("--label", default="app")
    args = p.parse_args(argv)

    init_db()
    try:
        with session_scope() as db:
            if args.cmd == "add":
                inst, s = instances.create(db, ACTOR, args.name, args.kind, args.memory, args.port, args.tailscale, args.note)
                print(f"✓ {inst.name}: {inst.kind}, port {inst.port}, {inst.maxmemory_mb} MB, policy "
                      f"{instances.PROFILES[inst.kind]['policy']}")
                print("Passwords are shown once. Put the URL in the app's .env as REDIS_URL.")
                _urls("App:", s["urls"])
                _urls("Monitoring (read only, e.g. redis_exporter):", s["monitor_urls"])
            elif args.cmd == "list":
                print(f"{'NAME':<20}{'TYPE':<9}{'PORT':<7}{'MEMORY':<10}{'STATE':<10}{'USED':<10}KEYS")
                for i in db.scalars(select(Instance).order_by(Instance.port)):
                    live = inspect.summary(i)
                    state = "up" if live.get("up") else ("stopped" if not i.enabled else "DOWN")
                    print(f"{i.name:<20}{i.kind:<9}{i.port:<7}{str(i.maxmemory_mb) + ' MB':<10}{state:<10}"
                          f"{live.get('used_memory_human') or '-':<10}{live.get('keys', '-')}")
            elif args.cmd == "rotate":
                out = instances.rotate(db, ACTOR, instances.get(db, args.name), args.which)
                _urls(f"New password for user '{out['user']}' (shown once):", out["urls"])
            elif args.cmd in ("start", "stop", "restart"):
                getattr(instances, args.cmd)(db, ACTOR, instances.get(db, args.name))
                print(f"✓ {args.name}: {args.cmd}")
            elif args.cmd == "remove":
                kept = instances.delete(db, ACTOR, instances.get(db, args.name), args.erase_data)
                print(f"✓ removed {args.name}" + (f"; data kept in {kept}" if kept else "; data erased"))
            elif args.cmd == "apikey":
                try:
                    row, token = cache_api.make_key(db, instances.get(db, args.name), args.label, ACTOR)
                except ValueError as exc:
                    print(f"✗ {exc}", file=sys.stderr)
                    return 1
                audit(db, ACTOR, "apikey.created", args.name, f"{row.label} ({row.hint}...)")
                print(f"Cache API key for {args.name} ({row.label}), shown once:")
                print(f"  {token}")
                print(f"  URL: https://redis.getcdn.link/cache/v1/{args.name}/<key>")
            elif args.cmd == "owner":
                from .auth import hash_password
                pw = getpass.getpass("Password (10+ characters): ")
                if len(pw) < 10:
                    print("too short", file=sys.stderr)
                    return 1
                name = args.username.lower()
                row = db.get(AdminUser, name)
                if row is None:
                    db.add(AdminUser(username=name, password_hash=hash_password(pw), role="owner"))
                else:
                    row.password_hash, row.role = hash_password(pw), "owner"
                audit(db, ACTOR, "admin.owner_set", detail=name)
                print(f"✓ {name} can sign in to the console as owner")
    except LookupError as exc:
        print(f"no instance named {exc}", file=sys.stderr)
        return 1
    except instances.InstanceError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
