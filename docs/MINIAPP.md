# Telegram Mini App — personal owner interface

The Mini App uses the same dialogue, context, pause and Google service stores as
the private bot chat. It does not emulate Telegram messages or manufacture
message IDs. Separate web action claims and existing resource revisions reject
replays and stale edits. No multi-user registration is implemented.

## What is implemented

- Overview, persistent navigation and emergency pause/resume.
- Known dialogues, username search, shared hide/restore list, model selection,
  explicit per-person reference, retained text memory/export and three timed
  Grok styles with a 20-minute lease. Existing 15-minute owner activity pause
  continues to take precedence.
- Personal AI requests and their private reference, separate general reference
  for replies to people. Paid requests happen only after an explicit action.
- Recent Gmail mail with separate sources, full bounded plain-text detail and
  an explicit AI summary button. Opening mail never requests an AI summary.
- Primary calendar agenda, collection of meeting details, fresh availability,
  owner confirmation, exactly identified creation and private success notices.
- Current settings, summaries and private notification controls.
- Fresh event detail, last five memory entries, local diagnostic counters and
  explicit inherited/effective model labels.
- A private journal of new summary/notification results; no reconstruction of
  earlier notices. Bounded text copies only, no resend on an uncertain delivery.
- Explicit microphone recording and transcription into an editable form. See
  [MINIAPP_VOICE.md](MINIAPP_VOICE.md); submitting the form remains a separate action.

## Authentication and delivery

`miniapp_auth.py` validates signed Telegram initData on the server, including
HMAC, fresh authentication time, exact configured owner, duplicate field rejection
and short session expiry. Browser data is not an authority. Opaque session cookies
are HttpOnly/Secure; exact origin, CSRF and a bounded durable action ledger protect
mutations. Private data is not persisted in browser storage or access logs.

Read `miniapp/CONTRACT.md` for the exact private API. The production static allowlist
contains only five public assets. The demo is an isolated localhost fixture and
must not be included in the production image. It never calls a real provider.

The endpoint is disabled by default. `SECRETARY_MINIAPP_ENABLED=1` additionally
requires a reviewed `SECRETARY_MINIAPP_ORIGIN` HTTPS origin. The listener binds to
127.0.0.1:8080. The current rootless Compose exposes no public ports. A stable TLS
endpoint/proxy and a reviewed launcher URL must be prepared before activation;
setting a URL alone is not deployment or acceptance. Never use a self-signed
certificate, disable host checks, expose an unauthenticated data endpoint or
use a workstation-dependent tunnel as a permanent server solution.

## Validation and release

Run the full Python check and `node --test miniapp/test_frontend.mjs`. Synthetic
HTTP tests cover actual loopback requests and failure/authorization paths. Desktop
and mobile browser QA checks navigation, empty/error states, confirmations and
mail/calendar/dialogue workflows. This does not replace a final launch in the
owner's Telegram client after a real HTTPS endpoint is enabled.

SQLite additions are bounded mail-summary, web action/command, owner journal
and voice-attempt tables. Journal recovery marks unfinished deliveries uncertain
without retrying. Voice attempts retain only accounting metadata and a content
fingerprint, never the audio or transcript. These additive tables
do not reset existing messages, contexts or Google account state. Follow the
existing immutable-image release, offline smoke and fresh backup/restore workflow.
Rollback to the preceding image keeps the current data volume; never silently
restore an old database after a calendar write.
