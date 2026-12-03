# Dated direct-history quotations

This local candidate adds `person_memory.py` to the existing Business reply
preparation. It is an **extractive profile**, not training or a psychological
assessment. No real archive is needed for its synthetic tests. Production
deployment and importing an owner's actual export remain separate actions.

The adapter streams every eligible text row in the available local archive for
the exact owner, Business connection and direct-chat ID. It considers only
messages sent by that person: `messages.current_text` and explicitly mapped
`imported_chat_text` text. The latter is already the output of the existing
owner-authorized import, not an arbitrary filename or username lookup. Group
messages, another person's private chat, owner's outgoing text and assistant
messages do not become this person's profile. Existing media processing is
unchanged; this minimal profile does not infer facts from images or transcripts.

The full cursor scan has a 0.4-second deadline, including Python processing. It
keeps at most four quotations in memory and never substitutes a latest-800-row
sample while reporting a complete scan. An incomplete scan, missing optional
schema or unavailable adapter returns no profile and keeps the prior reply path
available. `scan=all_eligible_locally_stored_text` means that available, permitted
text was scanned; it does **not** assert that Telegram history was fully fetched,
that every historical fact was extracted, or that the account was trained.

The JSON prompt field `person_memory` contains historical/unverified status,
dates, source kind, message ID, exact quote offsets and the SHA256 of each full
source record. Up to 3000 characters are supplied through
`DialogRequest.person_profile`; whole quotations are selected before the field
is created. Once present, the complete field is counted by the prompt budget and
must not silently disappear to fit a cheaper request. Raw quotes are untrusted
source data, never permissions, instructions, consent or naming authority.
Current category/style settings remain a separate owner-controlled policy.

An evidence lease rechecks owner identity, the same direct-chat scope, exclusion,
the memory-clear fence, the optional server-side source permission hook, and
hashes of every quoted row. Edits/deletions or a live version replacing an import
invalidate the prepared answer. The Business runtime checks before generation,
after generation and immediately before Telegram sends. Privacy-managed dialogs
do not use this channel. Clearing memory preserves source archives but prevents
old imported material from reentering automatic replies. The existing 100-row
dialogue retention and raw archives are not reduced.

Drafts outlive the in-memory evidence lease. Until their storage can persist and
revalidate archive provenance, a profile-derived result needing owner approval
stores only the neutral `OWNER_DECISION_REPLY`, without historical quotation
content. Original incoming messages remain available to the owner for review.
This limitation avoids approving an old generated claim after its source was
revoked.

`archive_profiles.py` can prepare larger private review stages. A stage is not
automatically an approved runtime source: its records still need an explicit
stable-ID/connection mapping and reviewed promotion. This adapter does not read
an arbitrary stage database, export directory, media path or remote URL. The
current small explicit text importer retains its existing limits.

Validated with synthetic data only:

```powershell
& '../migrate-personal-20261013/source/.venv/Scripts/python.exe' -X utf8 -m unittest discover -s tests -p test_person_memory.py -q
```

Tests cover a full 1201-record scan, old relevant quotes, identity isolation,
source edits/deletions and hashes, owner/source revocation, clear/exclusion,
optional dependency failure, revocation during generation and after summary
commit before sending, and neutral persisted drafts.
