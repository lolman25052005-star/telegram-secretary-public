# Owner chat draft adapter (R10)

`owner_drafts.py` adapts the existing `PersonalizationStore`; it is not a second
draft database or sender. `PersonalizationServiceMixin._send_personal_draft` is
the shared delivery path with the Mini App: current owner, exact connection,
rights, policy/privacy snapshots, durable one-way `claim_send`, final guards,
Telegram acknowledgement and assistant provenance archive.

`main.py` registers handlers in group -3, before generic owner input. Slow
preview and send operations run in at most four background jobs. Business
updates and manual owner intervention remain dispatchable while a send checks
the network. Shutdown cancels these jobs; cancellation after send starts records
uncertainty and cannot create a retry.

## Capabilities and persistence

Four additive tables:

- `owner_draft_cards`: random 24-character token, owner/bot/exact dialogue,
  immutable draft lease revisions, body SHA-256, privacy snapshot digest,
  expiry, acknowledged final card message ID and notification marker.
- `owner_draft_inputs`: one pending edit per owner/bot; exact card token,
  original message watermark and expiry. A one-use input read removes it.
- `owner_draft_message_watermarks`: rejects repeated admitted owner edit/list
  events. It is independent of personal AI task commands.
- `owner_draft_sources`: exact trusted input message IDs, not copies of chats.

No new table stores the answer text or private facts. Draft cleanup trigger
removes preview/source/input derivatives when the corresponding draft is
deleted. Existing primary draft schema remains compatible with older code.
Capabilities last ten minutes; at most 300 active cards per owner are admitted.
Source list is bounded at 100 IDs. List page size is six.

Capabilities are activated only after every preview part has been acknowledged.
The callback must come from the configured owner in their ordinary private bot
chat and on the exact bot-authored final message. Editing from either surface
changes the draft version; old capabilities cannot send a replacement body.
The current body must hash to the shown body. Privacy changes also invalidate
the capability. No name, username, copied caption or user text resolves a new
recipient.

`notify_new_draft(application, lease, guard=..., source_message_ids=...)` is the
Business runtime hook. It saves source identifiers and creates a one-attempt
notification marker for that draft version. Its guard is checked before every
part. The ordinary and official-document runtime paths invoke it after a real
ready draft exists. A failure never loses the underlying draft; reopening the
list can display it. An uncertain partial notification is not retried silently.

The pending input state survives restart, but a new callback or navigation
changes an in-process UI epoch. A late edit prompt cannot establish input capture
after Back. Ordinary incoming edits/forwards, outsider callbacks, Business
messages and stale owner events are not edit text.

## Delivery outcomes

`sending` is a one-way durable claim used by both interfaces. `sent` requires a
confirmed Telegram result. `uncertain` means the call may have delivered and
must not be repeated. `failed` is a terminal explicit `BadRequest`/`Forbidden`
rejection for the single Telegram message. Lost bookkeeping after an acknowledged
send yields a sent-with-warning result; the committed claim remains replay-safe.
This adapter adds no authority for attachments, Google Drive, meetings, third
party contact or unverified documents. Explicit document review retains the
existing separately labelled acknowledgement.

The Telegram adapter's successful owner guard returns `True`, matching the
Mini App contract. Shared delivery also passes it to the configured academic
store as a boolean predicate. Returning `None` incorrectly rejected valid owner
approvals before any send when that store was enabled. Offline tests cover the
real configured-store path, stale review cards, academic revocation and owner
changes. This fix does not revive old cards or retry uncertain deliveries.

## Important owner notifications

`owner_notification_attempts` is an additional metadata-only ledger for the
important/help/decision notification path. A SHA-256 of owner-scoped Telegram
connection/chat/message identity prevents duplicate delivery after restart,
uncertainty or pruning of the human-readable 100-item journal. Distinct message
IDs are new requests and are not coalesced. Text remains only in the bounded
existing owner journal. Failed critical admission yields no untracked send.
The fixed failure code is returned to the caller; ordinary journal rendering
failure does not itself retry delivery.

Runtime authorization callbacks can consult SQLite policy stores. Therefore
the journal evaluates those callbacks before its writer lock; the owner ID is
checked inside the same transaction before and after mutation. There are no
awaits in that operation, and each actual network part rechecks the full live
guard. This fixes a discovered nested `BEGIN IMMEDIATE` self-deadlock that was
previously hidden by best-effort journal writes.

## Validation and limits

See `tests/test_owner_drafts.py`, `tests/test_owner_draft_runtime.py`,
`tests/test_personalization_service.py`, `tests/test_owner_journal.py`,
`tests/test_journal_delivery.py`, and `docs/MESSAGE_TEMPLATES.md`.
Real Telegram mobile UI and production sending were deliberately not exercised;
transport and AI are mocked in these tests. A Telegram send already in flight
cannot be recalled. Old Telegram cards remain in history; their buttons report
current status or staleness rather than authorizing the old state. Source text
older than retained memory is explicitly unavailable, never fabricated.

Deployment requires the project's separate tested artifact, backup/restoration
and authorization workflow. Local code or a passing synthetic test is not
evidence that the installed server changed.
