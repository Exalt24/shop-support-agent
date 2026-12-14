"""Settings, all from the environment. Nothing here is a secret default: keys and tokens have no fallback."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping


@dataclass(frozen=True)
class Settings:
    dsn: str = "postgresql://postgres:localsuper@localhost:54941/wabrain"
    reader_dsn: str = ""                      # the wabrain_reader role; the MCP server refuses to start without it
    schema: str = ""                          # empty means the connection's default search path
    session: str = "default"
    waha_url: str = "http://localhost:3000"
    waha_api_key: str = ""
    hmac_key: str = ""                        # WAHA's webhook hmac.key; the receiver refuses to start without it
    approved: Mapping[str, str] = field(default_factory=dict)      # chat id -> label
    owner_ids: tuple[str, ...] = ()           # the owner's own WhatsApp ids (lid and c.us)
    owner_aliases: tuple[str, ...] = ()       # names people use for the owner in a message
    owner_tz: str = "Asia/Manila"
    mcp_token: str = ""                       # bearer token for the HTTP transport
    public_base_url: str = ""                 # only used to give search results a citation url
    allowed_hosts: tuple[str, ...] = ()       # Host headers the HTTP transport accepts besides localhost

    @staticmethod
    def from_env(env: Mapping[str, str] | None = None) -> "Settings":
        e = os.environ if env is None else env

        def csv(name: str) -> tuple[str, ...]:
            return tuple(x.strip() for x in e.get(name, "").split(",") if x.strip())

        approved: dict[str, str] = {}
        path = e.get("WABRAIN_APPROVED_FILE")
        if path:
            for row in json.loads(Path(path).read_text(encoding="utf-8")):
                approved[row["chat_id"]] = row.get("label") or row["chat_id"]
        base = Settings()
        return Settings(
            dsn=e.get("WABRAIN_DSN", base.dsn), reader_dsn=e.get("WABRAIN_READER_DSN", ""), schema=e.get("WABRAIN_SCHEMA", ""),
            session=e.get("WAHA_SESSION", "default"), waha_url=e.get("WAHA_URL", base.waha_url), waha_api_key=e.get("WAHA_API_KEY", ""),
            hmac_key=e.get("WABRAIN_HMAC_KEY", ""), approved=approved, owner_ids=csv("WABRAIN_OWNER_IDS"),
            owner_aliases=csv("WABRAIN_OWNER_ALIASES"), owner_tz=e.get("WABRAIN_OWNER_TZ", "Asia/Manila"),
            mcp_token=e.get("WABRAIN_MCP_TOKEN", ""), public_base_url=e.get("WABRAIN_PUBLIC_BASE_URL", ""),
            allowed_hosts=csv("WABRAIN_ALLOWED_HOSTS"),
        )
