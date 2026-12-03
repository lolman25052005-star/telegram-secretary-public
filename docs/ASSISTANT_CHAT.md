# Owner conversation in the Mini App

Local candidate, October 29, 2026. This change is not deployed evidence.

The main screen is a private conversation with the owner. The former overview
remains available under `Дела`; people/categories, files, mail and calendar retain
their existing screens. The conversational route drafts text only. It cannot read
mail/calendar on its own, create events, send messages to people or operate files.
Those actions remain in their existing authenticated sections and approval flows.

`GET assistant_chat` returns the authenticated owner's stored conversation and
revision. `POST ask` accepts the existing text/model fields plus `conversation:
true`, and the wrapper's expected revision. It never accepts client-supplied
history. Plain `ask` without that flag keeps its previous single-request behavior.
The response includes `answer` and the complete `conversation` snapshot.

SQLite stores up to 20 complete user/assistant exchanges per owner in two additive
tables, independent of Business memory, imported archives and explicit owner
reference context. Records are not copied between owners, dialogs or categories.
The UI does not store this history in browser localStorage. `Новый разговор`
requires the existing confirmation flow and current revision; it deletes these
chat pairs and invalidates pending answers. It does not clear explicit reference
context, Business memory or backups.

Every conversation request uses the existing maximum 3500-character new question
and 3000-character reference, plus at most 12000 characters of previous exchanges.
History is a contiguous recent tail of complete pairs, never mid-message cuts.
The response reports `context_pairs_used` and `context_pairs_total` for the last
request; the UI makes a shorter context visible. Stored history and provider
context are different limits. Model selection retains the existing explicit or
task/reference-based route; admitting and charging a call counts its entire
actual input including history. No extra summarization call is made.

The same configured provider handles the conversation: Claude when explicitly
enabled, otherwise the preserved OpenAI route. A separate instruction explains
that only supplied history is available and forbids claiming unexecuted actions.
No tools are supplied. Output has the existing 3500 UTF-16-unit limit including
the assistant signature.

A durable 45-second lease prevents two service instances from calling a provider
for the same conversation revision at once. Provider time is bounded to at most
30 seconds. Completion validates the current owner, exact lease/revision and
unchanged reference. Clear, ownership changes or a newer lease discard a late
answer. Failed calls release their lease when possible, otherwise it expires.
They are not replayed automatically; the existing web request ledger still
rejects duplicate request IDs. Client timeouts require reading the conversation
to determine whether a result was saved, not resubmitting a paid request.

The store checks owner identity in SQLite as well as the live callback. Reads
recheck owner and revision using a fresh database view after their transaction,
so a retained WAL snapshot cannot silently expose pre-revocation history.
Secrets, prompts and answers are not written to logs. Existing encrypted-host
access, private database and backup controls apply to the newly retained text.

Validation uses temporary SQLite, synthetic replies and mocked providers. Live
Claude access, Telegram delivery and deployment remain separate checks.
