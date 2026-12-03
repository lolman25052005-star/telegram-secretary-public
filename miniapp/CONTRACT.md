# Mini App v1 — frontend/backend contract

## Owner workspace additions (2026-10-06)

New navigation entries require explicit `capabilities.storage`, `.privacy`,
`.archive` true. All endpoints retain the same owner/session/CSRF enforcement.

`GET /storage` -> `{disk:{used_bytes,total_bytes,free_bytes},
memory:{used_bytes,total_bytes,scope:"container|server"},
totals:{archive_bytes,report_bytes,temporary_bytes},
items:[{id,name,kind,bytes,created_at,can_delete}],truncated?,note?,revision}`.
Missing measurements are displayed as unavailable, never as zero. `created_at`
may be epoch seconds or ISO. `storage.delete {id}` returns the existing one-use
confirmation challenge; repeat the same action with `confirmation_token` only
after owner confirmation. The opaque ID selects an immutable file identity.
No absolute filesystem path is accepted or displayed.

`GET /privacy` -> `{recipients:[{id,name,username,stealth,trusted_group,
custom_style,revision}],facts:[{id,label,text,level,allowed_recipient_ids}],revision}`.
`privacy.recipient {id,stealth,trusted_group,custom_style}`; group none/friend/classmate
is an organizational label with no authorization effect. Style max1000 characters.
`privacy.fact_save {id?,label,text,level,allowed_recipient_ids}`; label max80, text
max800, level public/trusted/selected. Both nonpublic levels require explicit
stable recipient IDs (max100), never model-inferred identity. `privacy.fact_delete`
uses the existing challenge then confirmation-token action. Screen revision is
included with all privacy actions. Private fact text is only in owner-rendered DOM.

`GET /archive` -> `{messages,imported_messages,recipients:[{id,name,username}],
max_import_bytes:16777216,max_import_records:5000,note,revision}`.
`POST /archive/import` is explicit multipart with fields `file` (JSON file, fixed
transport name export.json), `recipients` (JSON array of selected opaque IDs),
`idempotency_key` and CSRF header. Max file16MiB/max200 selected people. Server
enforces the actual limits and matches Telegram export identities to explicitly
selected known human dialogues. Result: `{data:{imported,duplicates,conflicts,
skipped_chats,skipped_messages,media_without_transcript,message?},revision:0}`.
No automatic retries, no client-side rewriting or invented media transcripts,
no provider request from this upload. The user receives actual result counters.

`summary.create` continues the existing action, with the formatted report document
sent privately to the owner in Telegram. No arbitrary download URL is accepted by
the browser. Display server message/summary and journal delivery state accurately.

Home screen state is obtained from official Telegram JS APIs only, separate from
backend authorization. A requested icon is not a confirmed installation. The
synthetic demo never installs an icon or calls Telegram, Google or AI services.

Calendar UI explicitly requests `GET /calendar?view=today` on `#calendar` and
`GET /calendar?view=week` on `#calendar/week`; `week` is reserved like existing
`new`/`preview`, not an event ID. The response includes `view`, `date` (YYYY-MM-DD),
`timezone:Europe/Moscow`, `limited:boolean`. Today means midnight00:00 through the
next Moscow midnight, including already-ended events; week means seven days from
today's midnight. Default API view may remain week for compatibility, but the UI
always sends its view. Event details retain `?id=<opaqueID>`. `limited` warns that
the event list is incomplete; empty/limited results never imply free time. Actual
availability remains the separate server-side free/busy check.

All endpoints are same-origin under `/api/v1`. Objects below are JSON. Text is
plain text, never HTML. IDs are opaque strings, URL-encoded by frontend. Only the
verified owner can read or mutate. There is no external link URL, API key, bot
token, server path, or Telegram initData in response data. No browser persistence.

`POST /session {init_data}` -> `{data:{csrf_token},revision:0}` plus HttpOnly session
cookie. `GET` endpoints and `POST /actions` return `{data:object,revision:integer}`.
Reload may repeat `/session` with the exact same nonempty initData and the already
issued HttpOnly cookie. The server compares its stored SHA-256 digest, rechecks
the current owner and original session expiry, then returns the existing CSRF.
It never renews the 900-second lease or sends another cookie on this path. A
different/missing/expired cookie cannot recover that session; new issuance still
requires the full HMAC, owner, 300-second launch age and single-use checks. Missing
initData remains unauthorized even with a cookie. On expiry reopen from Telegram.
Frontend adds wrapper revision to the resulting screen object if none is present.
Errors: `{error:{code,message}}` (frontend uses fixed localized safe messages).
401 = unauthorized, 403 = forbidden, 409 = stale/conflict, 429 = rate_limited;
other useful codes: not_ready, unavailable, unsupported, unknown.

All mutations: `POST /actions {action,payload,revision?,idempotency_key}` with
`X-CSRF-Token`. No retry on network/timeout/unknown. Request IDs are 128-bit random.
Return revision from current affected resource; root adapter validates appropriate
stored revisions, ownership/generation and one-use proposal confirmation. Client
does not turn a disabled capability into backend authorization.

## Screens

Optional fields can be omitted; collections default empty. Dates are ISO8601 with
zone (or epoch seconds for lease fields). Timestamps displayed in Europe/Moscow.

`GET /bootstrap`:

```json
{"owner":{"name":"Виктор"},"status":{"enabled":true,"google_ready":true,"grok_ready":true,"model":"auto","updated_at":"2026-09-14T09:00:00+03:00"},"counts":{"dialogs":3,"mail":4,"events":2},"capabilities":{"ask":true,"summaries":true,"notifications":true,"mail_summary":true,"calendar_create":true,"export":true,"grok":true},"connections":[{"id":"gmail","name":"Gmail","address":"owner@example.com","status":"ready"},{"id":"yandex","name":"Яндекс","status":"pending"}],"dialogs":[],"mail":[],"events":[]}
```

`GET /dialogs?offset=0&view=all|active&query=<known username>`:
`{items:[Dialog],has_more:false,offset:0,can_restore:false}`. Filtering by friendly
name is local; explicit username lookup uses query. `view=active` selects active
Grok leases on the server, before pagination. Shared hidden-list revision.

Dialog: `{id,name,username,model:"auto|luna|sol",excluded:false,paused_until:null,
grok_style:"normal|mock|aggressive|aggressive_mock",grok_expires_at:null,
context:"",memory:"",message_count:0,global_model:"auto|luna|sol",
effective_model:"auto|luna|sol",revision:integer}`. The configured per-dialog
`model=auto` inherits `global_model`; it means complexity routing only when
`effective_model=auto`. Display the per-dialog choice as "Общая".
`GET /dialogs?id=<opaque ID>` -> `{dialog:{...Dialog,memory_status:"ready|empty",
memory_recent:[{role:"human|owner|assistant",text,voice:boolean}]}}`.
Recent memory includes at most five complete entries from the existing bounded
store; no extra provider call. The store has no message timestamps, so do not
invent them. Recent entries are omitted from the paged list. Same identity for
all actions; memory clear/export uses the same chat memory store.

`GET /mail?source=all|gmail|yandex|university` -> `{items:[Mail],sources:[Connection],
checked_at:ISO,status:"ready|pending|error",note:"optional current sync explanation"}`.
Mail header: `{id,source,sender,subject,received_at,snippet,has_attachments:false}`.
`GET /mail?id=<opaque ID>` -> `{mail:{...Mail,body,recipient,attachments_count:0}}`.
`snippet` is bounded source preview, not an AI summary. **No automatic AI call on
any GET or navigation.** Body is plain text; never render links/HTML/images.

`GET /calendar` -> `{events:[Event],proposals:[Proposal],timezone:"Europe/Moscow"}`.
Event: `{id,title,start,end,all_day:false,location:""}`.
`GET /calendar?id=<opaque ID>` -> `{event:{...Event,description:""}}` reads the
fresh bounded detail of an event already issued to this session and Google
account generation. This is owner-only text; no external link, attendee object
or Google write. Deleted/cancelled events return `event_missing` (404), account
changes return `stale`, and failed reads return a fixed `unavailable` error.
Proposal: `{id,title,start,end,location,description,status:"awaiting|created|unknown",
revision,availability:"free|busy|unknown"}`. Contacts cannot access these responses.

`GET /settings` -> `{model:"auto|luna|sol",owner_model:"auto|luna|sol",enabled:true,
notifications_enabled:true,summary_schedule:["06:00","15:00","21:00"],
reply_delay_seconds:6,owner_pause_seconds:900,connections:[Connection],revision}`.
`owner_model` is the saved default for the Mini App AI-task form; it does not
change the separate automatic policy of personal tasks submitted in the chat.

`GET /status` -> `{...Settings,status:{database:"ready|missing|unavailable",
pending_messages:number|null,media_files:number|null,media_limited:boolean,
owner_ask:"enabled|disabled",voice:"enabled|disabled|invalid",
change_notifications:"configured",checked_at:ISO}}`. A missing or unreadable
database returns only `{status}` and revision zero; do not invent values for
absent settings. These are local counters and configuration, not a live test of
Business delivery, Google or AI. Media count is a lower bound when limited;
null means unavailable, not zero. Reads never open files' bodies, create a
missing database, scan recursively, or contact a provider. With a ready database
the settings revision is the same as `/settings`; diagnostic counters/time are
excluded from the revision used by pause and model controls.

`GET /context?scope=personal|business` -> `{scope,text,max_length:3000|800,revision}`.
Per-person context uses Dialog.context and dialog revision, not personal context.

`GET /journal?scope=summaries|notifications` ->
`{items:[{id,kind,created_at,updated_at,status,truncated,preview}],limit:100,retention_days:30}`.
`GET /journal?scope=...&id=<opaque ID>` -> `{item:{id,kind,created_at,updated_at,status,truncated,text}}`.
Times are epoch seconds. Kinds: summary, important, edit, delete. States:
preparing, ready, delivered, uncertain, unavailable. `uncertain` does not mean
failed delivery and must not offer resending. Preview is at most 300 characters,
detail at most 60,000; truncated content has an explicit marker. The entire
owner journal has one shared limit of 100 records for 30 days. These are copies
of newly requested/generated summaries and notifications from this release;
the journal cannot reconstruct past notices. No pagination or automatic AI call.
IDs are bound to session, owner and scope. A refresh does not change the journal.

## Explicit microphone input

Show recording only when `bootstrap.capabilities.voice_input === true`. The user
records, previews and explicitly chooses transcription. A returned transcript is
editable input, never an instruction to execute a calendar or AI action.

`POST /voice/transcribe` accepts `multipart/form-data` with exactly `audio`,
`purpose` (ask or calendar_draft), and `idempotency_key`, plus `X-CSRF-Token` and
the authenticated cookie. Audio limit is 5 MiB, total multipart 6 MiB, duration
60 decoded seconds. MIME: audio/webm, audio/ogg, audio/mp4, audio/wav, audio/x-wav;
Opus MIME parameters are accepted but do not establish the actual container.
The server admits only one upload/decode/transcription job at a time, no queue.
Normal JSON endpoints retain their 16 KiB limit.

Success: `{data:{text},revision:0}` with at most 4096 characters. Keep the complete
editable text; if the destination form has a smaller limit, ask the owner to
shorten it before the existing separate action. No silent truncation. Audio and
normalized WAV stay in bounded memory and are not saved as files. Only metadata
of attempts and reserved duration persists. Limits are 180 seconds and 12
attempts per UTC day for this web input, separate from Business/chat budgets.
ASR uses the existing configured provider/model without retries; failed or
cancelled paid attempts remain charged. The browser must not retry an uncertain
request or submit returned text automatically.

Errors: voice_invalid (422), voice_size_limit (413), voice_limit (429),
voice_failed (503), voice_transcript_limit (422), busy/not_ready and the existing
authorization/replay errors. All error text is fixed and private content stays
out of logs. Microphone permission remains the browser/Telegram user's choice;
unsupported clients keep working text input and a link to the private bot chat.

## Actions

Success default `{message:"localized confirmation"}`; frontend reloads current
screen. Action-specific return shapes below must be used where documented.

| action | payload | result / safeguards |
| --- | --- | --- |
| `secretary.set_enabled` | `{enabled:boolean}` | current state; never reset dialogues |
| `settings.set_model` | `{scope:"business"|"personal",model}` | server-selected allowed model |
| `context.save` | `{scope:"personal"|"business",text}` | matching context revision |
| `context.clear` | `{scope}` | modal owner confirmation, matching revision |
| `dialogs.hide` | `{}` | confirm, clear shared visible list only |
| `dialogs.restore` | `{}` | restore shared hidden list, if can_restore |
| `dialog.set_model` | `{id,model}` | exact stable dialog + revision |
| `dialog.set_excluded` | `{id,excluded:boolean}` | exact dialog + revision |
| `dialog.context_save` | `{id,text}` | 800 chars, revision |
| `dialog.context_clear` | `{id}` | confirm, revision |
| `dialog.memory_clear` | `{id}` | confirm, memory freshness/CAS on server |
| `dialog.export` | `{id}` | `{text,filename:"dialog.txt"}` or `{message}` if sent privately by bot; finite <=512KiB |
| `dialog.grok_start` | `{id,style:"mock"|"aggressive"|"aggressive_mock"}` | confirm, server-fixed1200 sec, owner pause overrides |
| `dialog.grok_stop` | `{id}` | stop only this dialog |
| `mail.refresh` | `{source:"all"|...}` | bounded current sync, no AI |
| `mail.summarize` | `{id}` | `{summary:"plain text",message?}`; ONLY explicit button; bounded/redacted email text, no attachments |
| `calendar.prepare` | `{text,draft_id?:string}` | `{draft:{id,title,start,end,location,description,revision,availability,status:"awaiting|needs_details",question?}}` |
| `calendar.confirm` | `{id}` | owner modal+fresh exact revision, `{status:"created|unknown|needs_reconfirmation",message}`; no blind retry |
| `calendar.reject` | `{id}` | owner confirm, pending only |
| `ask` | `{text,model:"auto|luna|sol",conversation?:true}` | `{answer,message?,conversation?}`; explicit paid action, text<=3500; conversation requires wrapper revision |
| `assistant_chat_clear` | `{}` then `{confirmation_token}` | revision checked and confirmation required; `{conversation,message}` |
| `summary.create` | `{}` | `{summary}` or `{message}` if existing private Telegram summary path |
| `notifications.connect` | `{}` | configured owner private chat only, no arbitrary recipient |
| `notifications.test` | `{}` | one explicit owner-private test |

Support flags false display an explanatory unavailable state with a working
"Открыть чат бота" button only if verified `bootstrap.bot_username` is available.
Missing flags are treated as supported for existing baseline features; server
must reject unsupported actions. Do not expose a success UI for a no-op.

`calendar.prepare` never inserts an event. Frontend displays title/time/location,
zone and current free/busy. Confirm exists only for `availability="free"` and
`status="awaiting"`; server independently rechecks all preconditions. Any timeout
or unknown stops the flow and offers reading agenda, not another insert request.

## Personal conversation

The home route `overview` and legacy `ask` alias read `/settings` and
`/assistant_chat` without starting AI. The previous dashboard is at `desk`.
`assistant_chat` returns `{available,revision,messages:[{role,text}],busy,
context_pairs_used,context_pairs_total,history_limit_pairs:20}`. Messages are
complete alternating user/assistant pairs, scoped to the authenticated owner.
The browser sends only the new text, chosen model and `conversation:true`;
history is selected on the server. If fewer previous pairs fit, the UI states
how many were included in the last answer. Failed sends preserve the draft and
block further sends until an explicit history read; they never retry AI.
Confirmed clearing requires a fresh empty history snapshot with newer revision.
No conversation text or draft is saved in local/session storage.

## Demo

Only `localhost`, `127.0.0.1`, `[::1]` and literal query `demo=1` select synthetic
`demo.mjs`. It never calls the live API. Always visible demonstration banner.
Production static allowlist must omit `demo.mjs`, tests and this document.
Production uses HTTPS, no wildcard CORS, response no-store, CSP restricts scripts
to self + official Telegram SDK and connections to self. Frontend uses no inline
script/handlers/eval, no private-data innerHTML, no external fonts/analytics.
