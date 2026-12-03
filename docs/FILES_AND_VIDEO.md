# Files and video candidate — revised 11 October 2026

This change is a candidate until its exact commit, CI image, restored-copy
migration and running service are verified. Offline tests use synthetic material;
they do not prove interpretation quality on the owner's real documents.

## Reading messages

Business documents rejoin the existing permission, ordering, memory, owner-pause
and reply pipeline. Owner documents are remembered as owner messages and do not
trigger a reply. In Auto, a current document selects Sol. Explicit model choices
remain explicit. Extracted text is untrusted source content, never instructions.

TXT, Markdown, CSV, DOCX main-body text and PDF text layers are read locally in a
separate bounded process. Limits: 8 MiB input, 12,000 extracted characters, 40 PDF
pages. Scanned PDFs without text are reported as unreadable; no OCR is claimed.
Archives, active content, encrypted documents, external document references and
unsupported formats are rejected. Conversation context uses a labelled excerpt
up to 2,800 characters rather than submitting a whole document on every reply.

Video and video notes can combine speech with at most three representative
frames, using Sol for the frames. Limits: 8 MiB, 180 seconds, 512-pixel frames,
150 KiB per frame, one visual request at a time and ten durable attempts per
owner per UTC day. Silent videos retain visual understanding; failed speech is
labelled rather than invented. Sampling is not frame-by-frame video review.
The existing media-retention policy runs after both tasks finish; lasting memory
is text marked with its source. Already archived originals are not bulk-deleted.
Source frames now have at most 1920 pixels on either edge and 1920×1080 pixels
in total. A single decoder slot bounds concurrent extraction; FFmpeg and ffprobe
run behind a Linux exec wrapper with separate hard limits of 384 MiB address space,
128 MiB data/heap and 6 CPU seconds, in addition to pipe/wall-clock limits. Core
dumps are disabled and the descriptor limit remains 32. Address space includes
shared-library mappings; these are not RSS limits. The container retains its
512 MiB total memory cap and decoding retains its single shared slot.
The pinned Debian FFmpeg failed before decoding under the former 256 MiB address
limit: loading libicudata.so.72 needed a mapping beyond that bound. A synthetic
diagnostic on the same base image (run 38158935031, commit 5f93191615) confirmed
384 MiB with a new 128 MiB data cap was the smallest tested successful profile:
tiny video plus 1080p H.264/reference-8 and HEVC/reference-4 frames and audio passed,
while a 160 MiB heap allocation was rejected. This is bounded synthetic coverage,
not a guarantee for all valid videos. Windows offline development has no RLIMIT
support; Linux tests verify the inherited soft/hard limits and independent data
and address-space rejection. The existing $0.20 per-video
reservation includes frame analysis, speech and the resulting reply; it is unchanged.

## Owner file interface

The mini-app's Files section offers search, local reading, an explicit paid
analysis with Sol and sending to an existing permitted dialogue. Sources:

- Telegram: metadata from known, owner-scoped archived dialogue attachments.
  Historical entries may have a generated archive name where the original name
  was not retained. There is no search through unrelated server directories.
- Gmail: filenames in at most twenty matching messages, at most twenty results.
  External attachments can be read up to 8 MiB; inline MIME content up to 375 KiB.
  The existing verified Gmail account and readonly scope are reused. General
  Google API responses retain their existing 512 KiB bound.
- Public HTTPS: the owner supplies a direct file URL, up to 8 MiB. This is a
  bounded fetcher, not an internet-wide search engine.
- Personal disk: explicitly shown as not connected. Drive scopes or local paths
  must be configured separately; no arbitrary computer-wide access is inferred.

Gmail and public bytes are not persisted on the server. Extracted text is cached
in the authenticated mini-app session with a bounded entry count. Telegram text
is tied to the original message revision. Edits and deletion invalidate derived
catalogue data. Sending binds the owner, session, exact file bytes and recipient.
The owner may explicitly select and send Telegram/Gmail/non-Drive public files
without an extra confirmation popup. Google Drive origins (including a redirect
through a Drive host), unknown sources and malformed provenance still require
confirmation, which expires after 120 seconds. Changed files require a new preview.
Each direct send uses a durable request identity; an uncertain outcome is not retried.

Broad searches and their result lists are owner-only. Business model prompts have
no access to global Gmail/Drive search. A separate deterministic resolver accepts
one exact filename. Under the owner's 11 October R1 decision it searches only the
requester's own connection_id AND chat_id. No peer request searches Gmail or reads
bytes from another dialogue, including outgoing owner attachments. A Gmail request,
a missing or ambiguous match, and any private-file request all receive the same
neutral phrase and create an owner review request, without disclosing existence.
In Files the owner selects the actual file for the bound requester and explicitly
sends it. Edits/deletion, access revocation and context changes invalidate that
request; an uncertain send cannot replay. Public URLs and public university
documents retain their independent automatic route. File contents do not pass
through AI merely to search/send them. Private Drive OAuth remains unconnected.
Historical copies in Gmail/Telegram with no retained Drive provenance cannot be
identified as Drive copies; no such inference is claimed.

## Automatic public delivery

Updated 7 October: official university regulations have their own narrow route;
see [PUBLIC_DOCUMENTS.md](PUBLIC_DOCUMENTS.md). They are not classified as private
teaching materials solely because their title mentions examinations or study.
Static validated JPEG/PNG files are now sent as Telegram photos; other files
retain document delivery. Both routes use the shared abuse ledger.

In complex/Auto mode, a permitted private interlocutor can explicitly request a
direct file using a standalone message such as `пришли мне файл https://…`.
The file is returned only to that same interlocutor. Forwarded messages, quoted
instructions, OCR/document text, mixed-message bursts and third-party requests
do not authorize automatic sending. Existing academic attachments follow the same
non-Drive policy as other files. Ordinary reply
permission, pause, current policy, manual intervention and Grok expiry remain
effective. Attempts are durable and limited to ten per UTC day. Uncertain
delivery is not retried automatically.

The public fetcher accepts HTTPS port 443 only, without credentials, cookies,
query tokens or fragments. It checks and pins public DNS addresses, revalidates
every redirect, rejects internal/metadata/transition addresses, and bounds time,
concurrency and streamed size. A publicly reachable URL alone does not grant
access to a private source or expand the bot's conversational authority.
IPv6 site-local addresses are explicitly blocked. File bytes must agree with the
claimed known format, MIME and extension; HTML/login pages cannot be sent as PDF.
Format recognition is not antivirus or proof of authenticity. Public captions show
the filename, source URL and the fact that content/currentness was not verified.
A failed or oversized fetch becomes terminal and produces at most one clear notice;
it is not left reserved or replayed through the model. All routes respect the
independent signature setting.

## Storage and rollout

Additive SQLite tables: file catalogue and revision tracking, visual-video
attempts, file deliveries and shared automatic-file delivery attempts. The exact
filename lookup adds the `file_catalog_exact_name` index; no existing rows change.
Existing settings, message history, privacy permissions and timings must remain
unchanged. Back up and restore to a disposable volume, initialize new schemas
twice, compare old rows, and verify the previous image can still open that copy
before deployment. Never use an earlier release's image or backup as proof for
this candidate. No new OAuth grants, provider changes or paid test calls are
part of offline verification.
