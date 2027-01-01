# Mutation harness groups

`tests/mutation_check.py` deletes one guard at a time from the real source, runs the suite and restores the file byte-exact. 677 mutants, all caught.

| Group | Mutants |
|---|---|
| The original core guards | 11 |
| Customer memory | 14 |
| Enquiry routing, lead capture and the Zoho client | 40 |
| Chat server and widget | 27 |
| MCP tools, the Zoho reads and the Zia client | 39 |
| Claude API provider | 74 |
| watsonx.ai provider | 120 |
| Discord handoff (`agent/discord_handoff.py`, run with `tests/mutation_check.py Discord`) | 19 |
| WhatsApp lane (`agent/whatsapp_lane.py`, run with `tests/mutation_check.py WhatsApp`) | 17 |
| Notion ticket log (`agent/notion_log.py`, run with `tests/mutation_check.py Notion`) | 14 |
| Google Calendar booking (`agent/gcal_booking.py` and the booking turn in `agent/core.py`, run with `tests/mutation_check.py GCal`) | 54 |
| xAI Grok chat provider and the Grok Imagine client (`agent/xai_http.py`, `xai_llm.py`, `xai_imagine.py` and their `config.py` and `llm.py` lines, run with `tests/mutation_check.py xAI`): 76 chat and shared layer, 82 image and video | 158 |
| Zendesk lane (`agent/zendesk.py` and one escalation-floor line found by its graded set, run with `tests/mutation_check.py Zendesk`) | 26 |
| Re:amaze lane (`agent/reamaze.py`, run with `tests/mutation_check.py Reamaze`) | 27 |
| Opt-out (`agent/optout.py` and the lines that honour it in the core, the lanes and `serve.py`, run with `tests/mutation_check.py OptOut`) | 20 |
| Insurance rule set (`agent/rules.py` and the lines that apply it, run with `tests/mutation_check.py Rules`) | 17 |

Six guards each have a test that fails without them: the identity check, the throttle-as-HTTP-200 handling, the legal-threat rule, the grounding guard, the number-word check and `status:active` product filtering.
