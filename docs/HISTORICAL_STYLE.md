# Historical style provenance

This adapter does not import an export, train model weights, send messages or call
a provider. It registers a small selection already promoted into the existing
same-dialogue `imported_chat_text` archive. The coordinator owns the separate
bounded import, fresh Business/human mapping, backup and activation checks.

`PersonalizationStore.register_history_source` accepts an `ArchiveRecord`, exact
export SHA256, `ArchiveRecord-v1` fingerprint, existing archive fingerprint and
current policy revision. The two hashes intentionally differ:

- Record: SHA256 of UTF-8 `json.dumps(asdict(record), ensure_ascii=False,
  sort_keys=True, separators=(',', ':'))`.
- Import: existing archive SHA256 of UTF-8 `json.dumps([sender_id, sent_at,
  source, text], ensure_ascii=False)`; its formatting is not changed.

Only outgoing owner text with an aware `unix_utc` date is eligible. Unknown export
authors remain `history/owner_unknown`; they never increment manual observations.
Forwarded/quoted/via-bot records and the known assistant footer are refused. The
pipeline must also exclude raw Desktop Business-bot fields before creating an
ArchiveRecord, because that older record type does not retain those fields.
An existing assistant-ledger inventory is required, and matching assistant keys
are rejected even when the text otherwise looks natural.

Registration requires exact owner/connection/chat/message/date/text/fingerprint
agreement with the imported source. Any current live message shadows that import,
including a deleted live version. One dialogue has at most 120 registered sources;
each contains source lineage, source revision and status, not another copy of the
text. Conflicting or revoked same-export identities cannot be overwritten.

Registration returns `source_id`, `source_revision=1`, and `record_schema`.
The trusted promotion then uses existing `add_example(source='history', ... )`
with that ID and the current revision, followed by `approve_example`. The example
must be an exact nonempty source substring. Approval is a separate explicit action;
legacy history strings remain visible for owner review but cannot enter prompts.
The Mini App's existing owner-example approval boundary is not relaxed.

Selection returns approved examples only from the exact dialogue. Category names
and membership do not move quotations or grant source access. The immutable source
hash/revision set travels in the existing `Policy` lease, is checked around prompt
creation and by existing `policy_current` checks after provider work and before
send. SQLite source-change triggers retire dependent examples, advance policy
revision/context, and cancel prepared/ready drafts in the same transaction. Edits,
deletes, assistant provenance, chat exclusion, memory clear, style-adaptation off,
and privacy fences revoke existing historical sources. Re-enabling a switch or
restoring old source text cannot revive those approvals. The existing live owner
edit/delete hooks also revoke imports whose message had no live row yet.

Read-only views validate without writing. The adapter does not create a missing
import archive or assistant ledger and does not reinterpret missing provenance as
verified empty data. SQLite sidecars and triggers are additive; unchanged legacy
tables retain their positional insert shape. New runtime module packaging is
listed explicitly in Dockerfile and `.dockerignore`.

The existing privacy-managed runtime excludes raw examples. This adapter preserves
that rule; a global managed privacy revision or an applicable history/clear fence
holds historical quotations. An unresolved source exclusion conservatively holds
the entire dialogue's archive adaptation rather than guessing source identity.

## Authorized numeric traits

The owner separately authorized bounded numeric archive style statistics under
managed privacy. `history_numeric_fence(key)` returns the current scope token;
`register_history_traits` requires that token, current personalization revision,
export SHA256, 10–500 original ArchiveRecords and their exact record fingerprints.
The caller must freshly verify the Business connection/human mapping and supply
only owner-authorized archive records. No import job or paid request is added.

The numerical sidecar stores source hashes, dates and lineage, not source text.
The existing imported archive is optional; if present, its source identity and
recomputed fingerprint must agree. Live records and assistant ledger keys shadow
the archive. Only integer counts, median lengths and percentages for punctuation,
emoji and lowercase starts enter `history_speech` for that exact dialogue. Names,
address forms, facts and quotations cannot enter this numeric payload. Historical
unknown/manual provenance is counted separately and never creates live manual
observations or approved raw examples. Raw examples remain blocked under managed
privacy. The Mini App reports numeric archive samples separately from both.

The profile binds current privacy revisions, recipient history fence and dialogue
control revision. A later privacy change, clear, source exclusion, owner edit or
delete, assistant identity, or adaptation disable retires it and invalidates
in-flight work. Re-enabling a switch does not revive it. A repeated exact active
selection is a no-op, including a different input order, and preserves drafts and
policy revision. At most 20 historical profiles remain per dialogue; changed
selections require a fresh owner-side promotion. No source permission, category
membership, send right or auto-reply switch is changed by promotion.

For a bounded rollback, `revoke_history_traits(key, profile_id,
expected_source_revision=..., expected_revision=...)` retires only that exact
active profile under both revision checks and returns the current Policy. It
cannot delete unrelated records, undo new incoming messages, restore an older
profile, or act on a superseded profile ID. Callers keep the returned profile ID
from changed promotions only; an idempotent no-op must not become rollback work.
Removing a Desktop export file outside the application is not a runtime database
event. The coordinator must retain its provenance receipt and explicitly revoke
its accepted profiles when retiring that source; runtime does not watch local
export files. The displayed numeric sample count belongs to one dialogue (at
most 500), not the combined archive total, and is never labelled manual training.

Offline checks use synthetic records only. New tests cover lineage, same-chat
isolation, absent/edited/deleted source rejection, manual-count separation, source
revocation and draft claims, readonly views, and actual Business runtime races
during model work and an awaited owner notification. Existing personalization,
adaptation and runtime suites remain part of the required check before promotion.
