# Limits against accidental or deliberate excessive use

Owner request: 2026-10-07, maximum USD 0.20 per video analysis. This change
preserves existing consent, access, memory, owner interruption and sending rules.

## Video budget

The USD 0.20 admission cap covers one video's sampled-frame description, speech
transcription, and its resulting reply, including an AUTO Luna-to-Sol escalation.
A batched reply is conservatively charged in full against **each** participating
video. Later independent conversation turns using saved text have their own
ordinary request limits; the cap is not a perpetual lifetime cost of those facts.

No provider call is sent unless its worst-case amount fits the durable remaining
allowance. Exact input counts include the structured-output schema and images;
the entire configured output allowance includes reasoning. Cache discounts are
not assumed; the input cache-write premium is reserved. Standard service tier is
explicit. Automatic retries are disabled. Failed/uncertain calls keep their
reservation. This conservative admission reserve is not a claim about the final
invoice and excludes currency conversion and taxes.

Known rates, checked 2026-10-07:

- Sol: reserve USD 5/M input (including 1.25x cache-write), USD 20/M output.
- Luna: reserve USD 0.25/M input (including 1.25x cache-write), USD 1.20/M output.
- Fixed `gpt-4o-mini-transcribe-2025-12-15`: reserve USD 0.03 per attempt,
  conservatively using its full 16,000 input/2,000 output limits at USD 1.25/5 per M.

Sources: [pricing](https://developers.openai.com/api/docs/pricing),
[Sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol),
[transcription model](https://developers.openai.com/api/docs/models/gpt-4o-mini-transcribe).
Revalidate before 2026-11-21. At expiry, unknown price, missing/invalid token count,
unavailable database, or incompatible model the video path stops before the next
paid call. Active Grok currently cannot process videos under this budget because
no xAI video price sheet has been approved; no silent provider switch occurs.

Videos remain limited to 8 MiB, 180 seconds, three sampled frames. This is a
selective visual description, not continuous understanding of every frame.
There are at most three attempts per hour and five per rolling 24 hours per
dialogue, ten per rolling 24 hours for the owner. Reusing a Telegram file identity
in that dialogue within 24 hours does not trigger another analysis.

## Other protective limits

- Paid provider calls across text, images, speech, file analysis, summaries and
  Grok: six/minute, thirty/hour, sixty/rolling 24 hours per dialogue; sixty/minute
  and three hundred/rolling 24 hours for the account. AUTO's two generations
  count separately. Direct owner actions share a separate owner peer bucket.
- Token counts: sixty/minute and six hundred/day per dialogue; one hundred eighty
  per minute and three thousand/day account-wide. No token-count endpoint flood
  bypasses admission. These counts do not consume paid-call slots.
- Heavy media/file work: eight attempts/ten minutes and forty/day per dialogue;
  direct owner file operations twenty/ten minutes and sixty/day; one hundred/day
  account-wide and 200 MiB of declared/reserved processing input. Public downloads
  reserve their full 8 MiB bound before fetching; repeated fetch/parse consumes
  another processing allowance. Cached Telegram text reads do not reparse.
- Existing voice seconds, image counts, mail-summary counts, HTTP authentication,
  request-size/time bounds, idempotency and concurrency limits remain active.

Quota/price refusals produce a deduplicated private owner notice (not repeated
messages to the interlocutor). MiniApp rejection uses its rate-limit error.
Nothing schedules a later paid retry for a rejected event.

## Durability and local resource safety

`abuse_clock`, `abuse_events`, `abuse_videos` are additive SQLite tables. Atomic
reservations validate the configured owner and bind videos to owner/connection/
chat. Clock rollback cannot reset counts or revive an expired recorded price
period. Events retain seven days, video hashes thirty days. No source message,
image, audio, filename or URL is stored in this ledger, only hashes/counts.

Untrusted MP4 header rewriting runs in a fixed isolated subprocess: five-second
parent deadline, bounded 8 MiB pipes, 192 MiB address-space/2 CPU-second limits
on Linux, and process reaping. Chunk offsets use binary search and a total
100,000-entry bound. Failed preprocessing still consumes early work admission.

Runtime startup always initializes the ledger. Missing initialization in deployed
environments fails closed. Unconfigured development adapters are a synthetic-test
seam; launching `main.py`, including development, activates the ledger.

## Validation and rollout

Tests cover exact boundary/excess, simultaneous reservations, restart, repeated
files/events, batched videos, AUTO escalation, unknown/expired prices, rollback,
owner revocation, early media refusal, no fallthrough after a budget refusal,
bounded parser work and existing runtime behavior. All local checks are synthetic;
they do not establish subjective visual/speech quality or a guaranteed final bill.
Deploy only the exact CI-tested image after a fresh backup/restore check. Older
code ignores the additive tables, but rolling back code also removes enforcement;
pause video automation before operating an older release.
