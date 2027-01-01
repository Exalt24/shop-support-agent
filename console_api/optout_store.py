"""The console's opt-out record (agent/optout.py): one row per store and contact, behind the same row level security as
the rest. Built per request, like the memory store, so it always carries the signed-in member's tenant."""
from __future__ import annotations

from . import db
from .auth import Member


class PgOptOuts:
    def __init__(self, m: Member):
        self._m = m

    def _scoped(self):
        return db.tx(tenant_id=self._m.tenant_id, user_id=self._m.user_id, role=self._m.role)

    def opted_out(self, contact: str) -> bool:
        with self._scoped() as c:
            return c.execute("select 1 from opt_outs where contact = %s", (contact,)).fetchone() is not None

    def opt_out(self, contact: str) -> None:
        with self._scoped() as c:
            c.execute("insert into opt_outs (tenant_id, contact) values (%s, %s) on conflict (tenant_id, contact) do nothing",
                      (self._m.tenant_id, contact))

    def opt_in(self, contact: str) -> None:
        with self._scoped() as c:
            c.execute("delete from opt_outs where contact = %s", (contact,))
