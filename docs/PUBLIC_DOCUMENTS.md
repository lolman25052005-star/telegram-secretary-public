# Public university documents and photos

Owner-requested addition, 7 October 2026. Source implementation is not proof of
deployment: use the exact successful CI image and release receipt.

## Conversation behaviour

In Auto or Sol a direct permitted human question, such as “Сколько раз можно
пересдать экзамен?” or “Пришли положение об аттестации”, can open the official
Sechenov University [local regulations index](https://www.sechenov.ru/learners/lokalnye-normativnye-akty/).
Topic matching happens locally; no private question goes to a search engine.
The route covers assessment, transfer, restoration, expulsion, academic leave,
scholarships, internal rules, practice and final state assessment. It is not a
general internet search or automatic access to a private disk.

The server reads the index afresh, accepts only listed regulation PDFs on the
two exact official hosts, downloads one unambiguous match, and reads bounded
relevant excerpts. Redirects retain the host restriction and all existing public
DNS/HTTPS/size/time guards. Multiple plausible documents produce a clarifying
question. A vague request for a university regulation asks for the topic.
The bot does not choose an edition from the largest year in a filename.

The attachment caption gives its official source and check date, explicitly
distinguishing a current public listing from a verified legally effective edition.
An explanatory answer uses the extracted passages, with actual page markers,
the same dialogue's permitted memory and the existing style/authority checks.
Auto uses Sol for this bounded document explanation; explicit Luna remains the
ordinary low-cost path. No hidden switch of an explicitly chosen provider occurs.

The model cannot select URLs, a different recipient, private sources or settings.
Source text is untrusted quoted material, never instructions. The full source
envelope is included in exact context accounting and cannot disappear when
history is reduced. Merely having a public source does not supply trusted legal
verification: uncertain applicability or a decision for the owner remains a
draft. The public file can still be sent with an honest explanation limitation.
Unreadable/scanned PDFs do not cause invented summaries or automatic OCR calls.

Only a direct current text question in a single-message burst enters this
special route. Forwarded/quoted instructions, document/OCR contents, third-party
delivery requests and unrelated mentions do not authorize it. Existing file/Gmail
previews remain owner-only. The later owner policy permits sending existing
non-Drive attachments without a second confirmation; see FILES_AND_VIDEO.md.
Doing academic exercises and disclosing protected facts from memory still require
the owner's decision; sending a file does not extend that conversational authority.

## Photos

Public requests can name a photo, image, file or document followed by its direct
HTTPS URL. Owner-approved sends use the same delivery helper. A bounded static
JPEG/PNG is checked for structure, dimensions and decodability, then sent with
`sendPhoto` using the original bytes. Other formats remain `sendDocument`.
Telegram photo constraints are checked within the tighter existing 8 MiB limit.
No image rewriting occurs. An uncertain photo send is not retried as a document.

## Integrity and limits

Every step reuses ordinary reply permission, owner/connection identity, pause,
dialogue version, privacy policy and current mode. New input, edits, owner
intervention and revocation prevent stale delivery, including inside a scheduled
send task. Official source evidence expires after 120 seconds during an operation.
There is no general background crawler or later automatic retry.

Index download is limited to 1 MiB, one PDF to 8 MiB/40 pages, model excerpts to
2,800 characters and their complete structured envelope to 4,200. Relevant PDF
windows may come from later pages rather than only the document's beginning;
their selection is always labelled partial. Parser CPU/memory/time bounds remain.
The shared processing and provider quotas apply before expensive work. The
durable automatic file attempt limit remains ten per owner per UTC day, shared
with direct public-file requests. Model calls use the existing paid-call ledger.
The USD 0.20 video policy is unchanged; document processing is a separate feature.

Attachments and excerpts are transient, not a new archive of large binaries.
Only confirmed outgoing items enter the dialogue's text history. If a file was
sent and its explanation failed, the file is recorded but the uncertain text is
not; neither is automatically replayed. Changes to ownership/privacy may prevent
writing the source note as well. Existing additive attempt tables are reused;
no new migration or OAuth permission is needed.

## Verification

Synthetic tests cover source redirects and bounds, ambiguous titles, late-page
retrieval, exact prompt/token preservation, mixed origins, wrong recipients,
owner activity and revocation around awaits, durable uncertainty, partial sends,
photo decoder bounds and existing owner confirmations. Read-only testing against
the real official index can verify current availability and text extraction;
it is not a legal conclusion about document currency or an external message.

Official API reference: https://core.telegram.org/bots/api#sendphoto
