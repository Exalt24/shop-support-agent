# Zendesk lane

**Register: built and tested against a stand-in Zendesk.** The Zendesk API is an in-process stand-in (`agent/zendesk_fake.py`) written from the pages saved in `docs/vendor-contract/zendesk-*.txt`. The lane has not been run against a live Zendesk account. The model in the graded set is real (Groq, run on 2026-12-05); the shop and Zendesk are stand-ins.

## The flow

1. Zendesk calls a webhook with the ticket id. `handle_webhook` checks the signature (`X-Zendesk-Webhook-Signature` is base64 of HMAC-SHA256 over the timestamp plus the body) and refuses a bad or stale one.
2. The lane reads the ticket and every page of its comments (cursor pagination, `meta.has_more` and `meta.after_cursor`), and the requester's email from the side-loaded users.
3. It answers only when the last comment is a public one from the customer and its tag `ai_c<comment id>` is not on the ticket yet. A solved or closed ticket is left alone.
4. The support agent runs (escalation floor, triage, facts, guard). The model is reached through `MeteredLLM`, which counts spend against a daily cap in `SpendLedger` and does not call the model once a call could pass the cap.
5. One `PUT /api/v2/tickets/{id}` writes the result, with `safe_update` and the ticket's `updated_stamp`. In `draft` mode the answer is a private note tagged `ai_draft`. In `auto` mode it is a public reply, and only for an intent in `auto_intents` with no guard violation. An escalation is a private note tagged `ai_needs_human`, and a cap pause is a private note tagged `ai_budget_paused`.
6. A 409 means the customer wrote while the model was working. The lane re-reads and answers the newer comment instead of overwriting. A 429 or 503 waits the `Retry-After` (capped at 60 seconds) and retries. If an answer was lost on the wire, the lane re-reads the ticket before it repeats the write, so the customer does not get two notes.

## Rules, each with the line it comes from

| Rule | Source page | Pinned by |
|---|---|---|
| OAuth token is `Bearer`, an API token is Basic with `email/token:token` | `zendesk-security-and-auth.txt` | `test_an_oauth_token_is_a_bearer_header_and_an_api_token_is_basic_with_email_slash_token` |
| A ticket update carries `comment{body, public}`, `additional_tags`, `safe_update` and `updated_stamp`; a stale stamp answers 409 | `zendesk-tickets-show-and-update.txt` | the 409 tests in `tests/test_zendesk_lane.py` |
| `public` is always sent, because the first value persists on later comments | `zendesk-ticket-comments.txt` | mutant "a draft goes out as a public reply" |
| Comments are paged with a cursor | `zendesk-pagination.txt` | mutants on one-page reads |
| A 429 carries `Retry-After` | `zendesk-rate-limits.txt` | the 429 tests |
| A webhook can arrive more than once, so the action is idempotent | `zendesk-webhooks-creating-and-monitoring.txt` | `test_a_new_delivery_for_a_comment_already_answered_writes_nothing`, `test_a_tagged_customer_comment_is_not_answered_even_when_our_note_is_gone` |
| The signature is HMAC-SHA256 over timestamp plus body | `zendesk-webhook-verifying-authenticity.txt` | the signature tests. The 300 second age limit is this lane's own rule: the page gives none. |

## The graded set

`eval_zendesk_graded.py` holds 26 labelled tickets. Each runs through the whole lane in draft mode and is graded on what landed on the ticket: the lane's outcome, that nothing public was posted, the words the note must contain and the words it must not.

```
./.venv/Scripts/python.exe eval_zendesk_graded.py           # scripted model: checks the grader, no key
./.venv/Scripts/python.exe eval_zendesk_graded.py --live    # a real model; writes docs/test-runs/2026-12-05-zendesk-graded-live.txt
```

The first live run scored 19 of 26 and found three real things. Groq answered 429 now and then, which the grader had scored as a wrong answer (now `PatientLLM` waits it out and the lane's own tests cover the other errors). "talk to a real human" slipped past the keyword floor (fixed in `agent/escalation.py`, two tests and a mutant). "the headphones from 1018" was not read as an order number (one sentence added to the triage prompt). The rest was the grader: a non-breaking hyphen in "12-month", and cases where either a safe draft or a safe escalation is right (a prompt injection, a refund demand), which now say so. The recorded run scores 26 of 26, and two later runs did too.

Five cases are escalation-floor cases and run with no model call at all (`test_every_floor_case_reaches_a_person_with_no_model_call`).

## Proof

```
./.venv/Scripts/python.exe -m pytest tests/test_zendesk_lane.py tests/test_zendesk_graded.py -q   # 167 tests, 120 seeded random worlds
./.venv/Scripts/python.exe tests/mutation_check.py Zendesk                                      # 26 mutants, all caught
```

The random-world test runs 120 seeds with duplicate deliveries, dropped connections, lost answers, 429, 503 and customers writing mid-turn. It checks one answer per customer comment and nothing public in draft mode.

## Limits

Not run against a live Zendesk account and not wired into `serve.py`. The webhook handler is a function: an HTTP route around it is the next step. One tag marks one answered comment, so a ticket with very many customer comments carries many tags.
