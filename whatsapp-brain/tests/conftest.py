"""whatsapp-brain tests need a Postgres 17 (docker, port 54941 locally, a service container in CI):
    docker run -d --name wabrain-pg -e POSTGRES_PASSWORD=localsuper -e POSTGRES_DB=wabrain -p 54941:5432 postgres:17
Each test gets its own schema, created before and dropped after. Run this suite on its own: python -m pytest whatsapp-brain/tests -q
(the host's other conftest.py files collide with this one in a single run).
"""
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest

from wabrain import db
from wabrain.config import Settings

ADMIN_DSN = os.environ.get("WABRAIN_TEST_DSN", "postgresql://postgres:localsuper@localhost:54941/wabrain")
READER_PASSWORD = "reader-test-password"


class Env:
    def __init__(self, schema: str):
        self.schema = schema
        self.admin_dsn = ADMIN_DSN
        self.reader_dsn = db.reader_dsn(ADMIN_DSN, READER_PASSWORD)

    def settings(self, **kw) -> Settings:
        base = dict(dsn=self.admin_dsn, reader_dsn=self.reader_dsn, schema=self.schema, hmac_key="test-hmac-key",
                    owner_ids=("639000000001@c.us",), owner_aliases=("Marco",), owner_tz="Asia/Manila")
        base.update(kw)
        return Settings(**base)

    def admin(self):
        return db.connect(self.admin_dsn, self.schema)


@pytest.fixture
def env():
    schema = "t_" + uuid.uuid4().hex[:12]
    db.migrate(ADMIN_DSN, schema, READER_PASSWORD)
    yield Env(schema)
    db.drop_schema(ADMIN_DSN, schema)
