"""Who may do what in the console.

Each console user has one role. Signing in with the admin token is the owner
role. Checks run on the server; the console only hides what you cannot use.
"""
from __future__ import annotations

from dataclasses import dataclass

PERMISSIONS = {
    "instances.view": "See instances, their health and connection details (never passwords)",
    "instances.manage": "Create instances, change memory, start, stop and restart",
    "instances.delete": "Delete an instance (its data is kept in data/deleted unless you choose otherwise)",
    "credentials.rotate": "Make new app and monitoring passwords (shown once)",
    "apikeys.manage": "Make and revoke cache API keys (shown once)",
    "keys.view": "Browse keys and read values",
    "keys.delete": "Delete single keys",
    "audit.view": "See the audit trail",
    "admins.manage": "Create console users and set their roles",
    "system.update": "Update get.redis to the latest version",
}

_ALL = set(PERMISSIONS)
ROLES: dict[str, dict] = {
    "owner": {"perms": _ALL, "label": "Owner: everything, including console users and updates"},
    "admin": {"perms": _ALL - {"admins.manage", "system.update"}, "label": "Admin: everything except console users and updates"},
    "developer": {"perms": {"instances.view", "keys.view", "credentials.rotate", "apikeys.manage", "instances.manage"},
                  "label": "Developer: create and run instances, browse keys; cannot delete"},
    "viewer": {"perms": {"instances.view", "audit.view"}, "label": "Viewer: read only, no key contents"},
}


@dataclass(frozen=True)
class Ctx:
    actor: str  # what the audit trail records: "admin" (token) or "admin:<username>"
    username: str | None
    role: str

    @property
    def perms(self) -> set[str]:
        return ROLES[self.role]["perms"]

    def can(self, perm: str) -> bool:
        return perm in self.perms
