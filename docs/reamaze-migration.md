# Re:amaze migration

**Register: built and tested against a stand-in Re:amaze.** The Re:amaze API is an in-process stand-in (`agent/reamaze_fake.py`) written from the pages saved in `docs/vendor-contract/reamaze-*.txt`. The migration has not been run against a live Re:amaze account.

## The flow

1. `plan` reads the target brand's channels and every conversation of the source brand (`filter=all`, because the default hides archived ones), with every page of messages for each. It writes nothing. A conversation whose channel has no counterpart in the target, one with no copyable message, one whose author has no email, and a target channel that belongs to another brand are all listed, so one run shows every problem.
2. `run` refuses to write while the plan has a problem. Otherwise it copies conversations oldest first. A conversation is created with its subject, channel, tags, status, author and first message, then the other messages are posted in order with their sender and visibility (regular or internal note).
3. Every write sets `suppress_notifications`, `suppress_autoresolve` and `suppress_surveys`, so no customer is emailed, no staff message marks the copy Done and no survey is sent.
4. Each target conversation carries a marker tag (`mig_<source brand>_<source slug>`) and each message the `origin_id` `mig:<brand>:<slug>:<n>`. A rerun looks the marker up first, reads which messages are already there and posts only the missing ones. A conversation that holds a later message without an earlier one is reported for a person to look at, never filled in.
5. A timeout or a 5xx does not say whether a write landed, so before a retry the copy is looked up again and the write is not repeated when it is already there. A 429 waits the `Retry-After` header when there is one. A 401 or 403 stops the whole run.
6. `verify` reads the target back, matches each source conversation by its marker and reports anything missing, doubled, in the wrong channel or brand, or different in subject, status, author, tags, message count, text, order, sender, visibility or attachments. A copy with no conversation behind it is reported too. `strip-markers` removes the marker tags once verify is clean.

## Rules, each with the line it comes from

| Rule | Source page | Pinned by |
|---|---|---|
| A request is scoped by the brand in the host, auth is Basic with the login email and API token, and it asks for JSON | `reamaze-api-introduction.txt` | `test_a_request_asks_for_json_with_basic_auth_on_the_brand_host`, `test_the_target_is_never_reached_with_the_source_token` |
| The list hides archived conversations unless `filter=all`, and pages with `page`, `page_count`, `total_count` | `reamaze-get-conversations.txt` | `test_archived_conversations_are_copied_too`, `test_every_page_of_conversations_and_messages_is_read`, `test_a_short_read_is_refused_not_trusted` |
| Messages come newest first, so they are put back in order | `reamaze-get-messages.txt` | the first test in `tests/test_reamaze_migrate.py` |
| Visibility 2 is a collision detected line, not a message | `reamaze-get-messages.txt` | `test_collision_detected_lines_are_not_copied_and_are_counted` |
| Category is a channel slug, status and tags can be set at creation | `reamaze-post-conversations.txt` | the channel and status tests |
| `origin_id` helps prevent duplicates (it is stored, never relied on to refuse a repeat) | `reamaze-post-messages.txt` | the crash at every write test, the lost answer tests |
| The three `suppress_` flags stop emails, auto resolve and surveys | `reamaze-post-conversations.txt`, `reamaze-post-messages.txt` | `test_no_customer_is_emailed_by_a_write`, `test_a_staff_message_does_not_mark_the_copy_done` |
| A channel names its brand | `reamaze-get-channels.txt` | `test_a_channel_of_another_brand_in_the_target_is_a_problem` |
| A 429 is the rate limit answer | `reamaze-api-introduction.txt` | `test_a_429_waits_the_retry_after_it_was_given_and_goes_on` |

## Limits, stated plainly

- **Dates.** The saved pages document no `created_at` on a write, so a copied message carries the time of the migration. `--date-footer` adds the original time to each message body, and the report lists the source times either way.
- **Staff must exist in the target.** A message is posted with its sender's name and email. The migration does not create staff users, and the assignee is copied only with `--keep-assignee`.
- **Attachments** are passed on by the URL the source gives, which Re:amaze has to be able to fetch. An attachment behind a login the target cannot use is reported by verify as a difference.
- **The first message** of a conversation is posted as the conversation's author, as the create call documents. A conversation that a staff member started shows a sender difference in verify.
- **A finished copy is left alone.** Statuses and tags are repaired only on a conversation written during the run, so a rerun never undoes what the team did in the target since.
- **What the stand-in does not know:** the real rate limit, automations, email delivery, customer merging and field limits. The day a live account answers differently, the stand-in was wrong.
