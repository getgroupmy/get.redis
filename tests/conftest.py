import base64
import os
import shutil
import tempfile

_tmp = tempfile.mkdtemp(prefix="getredis-test-")
os.environ.update({
    "GETREDIS_ADMIN_TOKEN": "test-admin-token-0123456789abcdef",
    "GETREDIS_SECRET_KEY": base64.b64encode(b"s" * 32).decode(),
    "GETREDIS_DATA_DIR": _tmp,
    "GETREDIS_SUPERVISOR": "process",  # real redis-server processes, no launchd
    "GETREDIS_PORT_START": "16379",
    "GETREDIS_MEMORY_BUDGET_MB": "2048",
})

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ADMIN = {"X-Admin-Token": os.environ["GETREDIS_ADMIN_TOKEN"]}

if not shutil.which("redis-server"):
    pytest.skip("redis-server is not installed", allow_module_level=True)


@pytest.fixture(scope="session")
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c
    # stop every instance the tests started
    from app.db import Instance, session_scope
    from app.supervisor import get_supervisor
    from sqlalchemy import select
    with session_scope() as db:
        for i in db.scalars(select(Instance)):
            get_supervisor().remove(i.name)
    shutil.rmtree(_tmp, ignore_errors=True)
