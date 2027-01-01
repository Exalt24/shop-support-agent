"""HTTP front for the agent, so an n8n workflow (or anything else) can call it.

    POST /support   {"message": "...", "email": "customer@example.com", "conversation_id": "optional"}  ->  the agent's Result as JSON
    GET  /health

With CHAT_TENANTS_FILE set it also serves the embeddable chat widget for several websites: /api/chat/config, /api/chat/message
and /widget/widget.js (see docs/chat-widget.md). Needs CHAT_SIGNING_KEY (at least 32 characters) and one ZOHO_<KEY>_* set of
variables per tenant; CHAT_TRUST_PROXY=1 only when a proxy of yours sets X-Forwarded-For.

With ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET and ZOHO_REFRESH_TOKEN set (see docs/enquiry-routing.md) the agent also routes enquiries and
captures consented leads, and the answer carries an "enquiry" object. Send the same conversation_id on every turn of a chat.

The model is Groq unless LLM_PROVIDER=anthropic, which uses the Claude API (ANTHROPIC_API_KEY, model claude-sonnet-5-5; see
README.md, "Claude API provider"), or LLM_PROVIDER=watsonx, which uses IBM watsonx.ai (WATSONX_API_KEY and WATSONX_PROJECT_ID;
see docs/watsonx.md), or LLM_PROVIDER=xai, which uses xAI's Grok (XAI_API_KEY; see docs/xai-grok.md).

An escalated turn opens a staff ticket when NOTION_TOKEN and NOTION_DATA_SOURCE_ID (docs/notion-log.md) or DISCORD_BOT_TOKEN
and DISCORD_CHANNEL_ID (docs/discord-handoff.md) are set; with DISCORD_PUBLIC_KEY the buttons answer at POST /discord/interactions.
With WHATSAPP_APP_SECRET, WHATSAPP_VERIFY_TOKEN, WHATSAPP_PHONE_NUMBER_ID and WHATSAPP_ACCESS_TOKEN set, Meta's webhook is
served at /whatsapp/webhook (docs/whatsapp-lane.md).

AGENT_RULES picks the reply rules (agent/rules.py): "shop", the default, or "insurance", which keeps approval, cover, premiums
and payouts for a person and answers only from policy_insurance.md. A widget tenant can name its own with "rules".

A message that is just STOP, UNSUBSCRIBE and the like opts the contact out on every front: one confirmation, then "action":
"suppressed" with an empty reply, which a caller must not send. START opts back in. The record is logs/opt_outs.jsonl.

If SUPPORT_AGENT_KEY is set, requests must carry it in X-Agent-Key. The agent reads orders, so the
endpoint is not left open by default on any machine that sets a key.
"""
from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from typing import Callable, Mapping

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from agent.audit import AuditLog
from agent.chat_api import ChatBackend
from agent.chat_guard import ConversationSigner
from agent.config import load_settings
from agent.core import SupportAgent
from agent.handoff import Handoffs, handoffs_from_env
from agent.leads import desk_from_env
from agent.llm import build_llm
from agent.optout import FileOptOuts, OptOuts
from agent.policy import load_policy
from agent.rules import rule_set
from agent.shopify import ShopifyAdmin
from agent.tenants import TenantRegistry, desk_for, zoho_settings_for
from agent.whatsapp_lane import WhatsAppDesk
from agent.zoho_crm import ZohoCrmClient

HERE = Path(__file__).resolve().parent
OPT_OUTS = HERE / "logs" / "opt_outs.jsonl"


class SupportRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    email: str = Field(min_length=3, max_length=320)
    conversation_id: str | None = Field(default=None, max_length=100)  # lets a lead dialogue span turns; without it the email is the key


WHATSAPP_VARS = ("WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_ACCESS_TOKEN")


def build_default_agent(handoff: Handoffs | None = None) -> SupportAgent:
    s = load_settings()
    rules = rule_set(os.environ.get("AGENT_RULES"))
    return SupportAgent(build_llm(s), ShopifyAdmin(s), load_policy(HERE / rules.policy_file),
                        AuditLog(HERE / "logs" / "audit.jsonl"), enquiry=desk_from_env(), handoff=handoff,
                        rules=rules, optouts=FileOptOuts(OPT_OUTS))


def whatsapp_from_env(env: Mapping[str, str], agent: Callable[[], SupportAgent], audit=lambda record: None,
                      optouts: OptOuts | None = None) -> WhatsAppDesk | None:
    """None unless all four variables are set; some of them stops the start with what is missing. A WhatsApp sender has no
    email, so the agent answers what needs none and asks for the rest; an escalation opens a ticket like any other."""
    missing = [n for n in WHATSAPP_VARS if not env.get(n)]
    if len(missing) == len(WHATSAPP_VARS):
        return None
    if missing:
        raise RuntimeError("WhatsApp needs %s as well" % ", ".join(missing))
    return WhatsAppDesk(app_secret=env["WHATSAPP_APP_SECRET"], verify_token=env["WHATSAPP_VERIFY_TOKEN"],
                        phone_number_id=env["WHATSAPP_PHONE_NUMBER_ID"], access_token=env["WHATSAPP_ACCESS_TOKEN"],
                        responder=lambda text, conversation: agent().handle(text, "", conversation), audit=audit,
                        muted=optouts.opted_out if optouts else lambda conversation: False)


def chat_from_env(env: Mapping[str, str] | None = None, handoff: Handoffs | None = None) -> ChatBackend | None:
    """The widget backend: None unless CHAT_TENANTS_FILE is set, so a deployment without it serves exactly what it did before.
    The model, the shop and the policy are shared; each tenant gets its own lead desk (routing table, Zoho settings)."""
    env = os.environ if env is None else env
    path = env.get("CHAT_TENANTS_FILE")
    if not path:
        return None
    key = env.get("CHAT_SIGNING_KEY") or ""
    if len(key) < 32:
        raise RuntimeError("CHAT_SIGNING_KEY must be set to a random string of at least 32 characters")
    registry = TenantRegistry.from_file(Path(path))
    s = load_settings()
    llm, shop, audit = build_llm(s), ShopifyAdmin(s), AuditLog(HERE / "logs" / "audit.jsonl")
    optouts = FileOptOuts(OPT_OUTS)
    # Each tenant's rule set and approved text are read now too, so a bad name or a missing file stops the start.
    rules = {t.id: rule_set(t.rules or env.get("AGENT_RULES")) for t in registry.tenants}
    policies = {t.id: load_policy(HERE / rules[t.id].policy_file) for t in registry.tenants}
    # Credentials for every tenant are read now, so a missing variable stops the server at start and not on a visitor's first lead.
    crms = {t.id: ZohoCrmClient(zoho_settings_for(t, env)) for t in registry.tenants}
    return ChatBackend(registry, ConversationSigner(key.encode("utf-8")),
                       lambda t: SupportAgent(llm, shop, policies[t.id], audit, None, desk_for(t, crms[t.id], date.today),
                                              handoff=handoff, rules=rules[t.id], optouts=optouts),
                       trust_proxy=env.get("CHAT_TRUST_PROXY") == "1")


def create_app(agent_factory: Callable[[], SupportAgent] | None = None, api_key: str | None = None,
               chat: ChatBackend | None = None, handoffs: Handoffs | None = None,
               whatsapp_env: Mapping[str, str] | None = None, optouts: OptOuts | None = None) -> FastAPI:
    app = FastAPI(title="shop-support-agent")
    if chat:
        chat.mount(app)
    state: dict = {}
    required = api_key if api_key is not None else os.environ.get("SUPPORT_AGENT_KEY")

    def agent() -> SupportAgent:
        if "agent" not in state:
            state["agent"] = agent_factory() if agent_factory else build_default_agent(handoffs)
        return state["agent"]

    whatsapp = whatsapp_from_env(whatsapp_env or {}, agent, optouts=optouts)
    if whatsapp:
        @app.get("/whatsapp/webhook")
        def whatsapp_verify(request: Request):
            status, challenge = whatsapp.handshake(request.query_params)
            return PlainTextResponse(challenge, status_code=status)

        @app.post("/whatsapp/webhook")
        async def whatsapp_receive(request: Request):
            status, body = await run_in_threadpool(whatsapp.receive, request.headers, await request.body())
            return JSONResponse(body, status_code=status)

    if handoffs and handoffs.desk:
        @app.post("/discord/interactions")
        async def discord_interaction(request: Request):
            status, body = handoffs.desk.handle(request.headers, await request.body())
            return JSONResponse(body, status_code=status)

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    @app.post("/support")
    def support(req: SupportRequest, x_agent_key: str | None = Header(default=None)) -> dict:
        if required and x_agent_key != required:
            raise HTTPException(status_code=401, detail="bad or missing X-Agent-Key")
        r = agent().handle(req.message, req.email, req.conversation_id)
        out = {"action": r.action, "reply": r.reply, "intent": r.intent, "order": r.order_name,
               "escalation_reason": r.escalation_reason, "steps": r.steps}
        if r.enquiry:  # only when a CRM is configured: the queue and follow-up for n8n or a helpdesk to branch on
            out["enquiry"] = {"intent": r.enquiry.intent, "queue": r.enquiry.queue, "follow_up": r.enquiry.follow_up,
                              "lead": r.enquiry.lead_status}
        return out

    return app


_handoffs = handoffs_from_env(os.environ, AuditLog(HERE / "logs" / "audit.jsonl").write)
app = create_app(chat=chat_from_env(handoff=_handoffs), handoffs=_handoffs, whatsapp_env=os.environ,
                 optouts=FileOptOuts(OPT_OUTS))
