"""Connections and the schema. Two roles on purpose: the receiver writes, the MCP server reads as `wabrain_reader`.

The reader is read only twice over. The role has SELECT and nothing else, and its connection also starts with
`default_transaction_read_only = on`, so a write is refused by the role even if someone turns the setting off.
"""
from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

READER_ROLE = "wabrain_reader"
SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def connect(dsn: str, schema: str = "", read_only: bool = False) -> psycopg.Connection:
    """An autocommit connection. `schema` becomes the search path; `read_only` starts every transaction read only."""
    options = []
    if schema:
        options.append("-c search_path=%s" % schema)
    if read_only:
        options.append("-c default_transaction_read_only=on")
    kwargs = {"options": " ".join(options)} if options else {}
    return psycopg.connect(dsn, autocommit=True, **kwargs)


def reader_dsn(dsn: str, password: str) -> str:
    parts = conninfo_to_dict(dsn)
    parts["user"] = READER_ROLE
    parts["password"] = password
    return make_conninfo(**parts)


def migrate(admin_dsn: str, schema: str = "public", reader_password: str = "") -> None:
    """Create the schema and tables, then the reader role with SELECT on them. Safe to run again."""
    with psycopg.connect(admin_dsn, autocommit=True) as c:
        if schema != "public":
            c.execute(sql.SQL("create schema if not exists {}").format(sql.Identifier(schema)))
        c.execute(sql.SQL("set search_path = {}").format(sql.Identifier(schema)))
        c.execute(SCHEMA_FILE.read_text(encoding="utf-8"))
        if reader_password:
            exists = c.execute("select 1 from pg_roles where rolname = %s", (READER_ROLE,)).fetchone()
            verb = "alter" if exists else "create"
            c.execute(sql.SQL("{} role {} login password {}").format(sql.SQL(verb), sql.Identifier(READER_ROLE), sql.Literal(reader_password)))
            ident = sql.Identifier(schema)
            c.execute(sql.SQL("grant usage on schema {} to {}").format(ident, sql.Identifier(READER_ROLE)))
            c.execute(sql.SQL("grant select on all tables in schema {} to {}").format(ident, sql.Identifier(READER_ROLE)))


def drop_schema(admin_dsn: str, schema: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True) as c:
        c.execute(sql.SQL("drop schema if exists {} cascade").format(sql.Identifier(schema)))


def main(argv: list[str] | None = None) -> int:
    """python -m wabrain.db migrate: WABRAIN_DSN (admin), WABRAIN_SCHEMA (default public) and WABRAIN_READER_PASSWORD from the environment."""
    import os
    import sys
    args = sys.argv[1:] if argv is None else argv
    if args != ["migrate"] or not os.environ.get("WABRAIN_READER_PASSWORD"):
        print("usage: WABRAIN_DSN=... WABRAIN_READER_PASSWORD=... python -m wabrain.db migrate", file=sys.stderr)
        return 2
    migrate(os.environ.get("WABRAIN_DSN", "postgresql://postgres:localsuper@localhost:54941/wabrain"),
            os.environ.get("WABRAIN_SCHEMA") or "public", os.environ["WABRAIN_READER_PASSWORD"])
    print("migrated: tables, and the read only role %s" % READER_ROLE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
