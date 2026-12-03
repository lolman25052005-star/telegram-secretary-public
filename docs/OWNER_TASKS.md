# Private owner text tasks

`/ask <text>` accepts an original ordinary message from the registered owner's private chat with the bot. It also passes the existing `check_owner` gate. Groups, outsiders, bots, Business messages and edits cannot use this route. The handler registers even when the feature is disabled, so the owner can receive a fixed status notice.

The command drafts a text answer only. It cannot run tools, browse, download documents, change files, send messages to other people or access conversation memory. It does not implement the separate manual Grok requirement. This small interface implements the user's owner-only personal-task and automatic-routing requests recorded in «Стоимость API бота», thread `6aa23da6-13d0-83ed-b083-e6bb14386b8f`, turns `d8c36630-9231-4aff-82d4-af552c4b6c2f` and `a77c9b5d-a797-41f3-8988-9fd4ef4fe759`. The command name and thresholds are reversible engineering choices.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `SECRETARY_OWNER_ASK_ENABLED` | `0` | Only `1` enables owner AI tasks |
| `SECRETARY_OWNER_COMPLEX_MODEL` | empty | Empty keeps all tasks on Luna; only `gpt-5.6-sol` is accepted as an optional complex route |
| `SECRETARY_OWNER_COMPLEX_THRESHOLD_CHARS` | `2000` | Combined whitespace-normalized task/reference size threshold for configured Sol; valid range 64–3500; structured-input rule below also applies |
| `SECRETARY_OWNER_MAX_OUTPUT_TOKENS` | `1024` | Luna output cap, 256–4096 |
| `SECRETARY_OWNER_COMPLEX_MAX_OUTPUT_TOKENS` | `2048` | Optional Sol output cap, 256–4096 |
| `SECRETARY_OWNER_REQUEST_TIMEOUT_SECONDS` | `30` | Total asynchronous provider timeout, 5–30 seconds |

Model selection is a deterministic volume/structure heuristic, not a semantic complexity classifier. Luna remains the default. Only when Sol is configured, it is selected if either the combined whitespace-normalized task/reference size reaches the threshold, or that size reaches half the threshold (rounded up) and the two inputs together contain at least six substantial lines. For routing only, leading/trailing whitespace is removed and each run of whitespace becomes one space; each original line is measured the same way for the structure count. A substantial line has at least 24 normalized characters; blank/tiny/padded lines do not count. At the default threshold this means 2000 characters, or 1000 characters with six substantial lines. Original text and reference context are preserved in storage and provider input, and raw input limits remain unchanged. These are engineering choices, without a measured quality or monetary-budget guarantee. The rule does not parse model names, roles, commands or semantic keywords; mentioning “Sol” or “Grok” has no special effect. Content volume and substantial line structure can change the route; repeated spaces alone cannot. No paid classifier or other provider is used. Enabling the complex model requires an explicit configuration decision and can increase costs. Invalid settings fail closed; configuration changes require an application restart. The existing staging key is reused only after an authorized task has a durable reservation; no new key is needed. Luna and Sol use text [Responses](https://developers.openai.com/api/reference/python/resources/responses/methods/create) with no tools, `store=False` and zero retries; [Luna](https://developers.openai.com/api/docs/models/gpt-5.6-luna), [Sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol).

Input is at most 3500 raw characters after the command separator. There is one active task and at most two waiting tasks. Each accepted command is durably recorded before scheduling with a provisional task-only selection, then conditionally changed to started before loading context. The worker selects the final model using that execution-time snapshot and atomically changes started to routed while writing the final model/output cap. The provider is entered only after successful routing and a fresh owner check. A failed or uncertain route commit makes no AI call. The unique bot/owner/chat/message key prevents a duplicate across restart from triggering another request. Queued, started, routed and uncertain attempts are never replayed automatically. The existing table stores IDs, model, caps, status and timestamps; it stores no prompt or answer. The added routed value uses its existing unrestricted TEXT status column, without schema migration. Previous code also refuses these existing keys after rollback; it does not resume or automatically complete their status.

The result is sent once as plain text with link previews disabled and the assistant signature. The whole result must fit 3500 UTF-16 units, including the signature; invalid Unicode and oversized results are rejected. Ownership is checked again before the provider and before delivery. Provider and delivery errors expose only fixed notices, with no raw prompt/answer/error logging and no automatic retry. A new command is a new attempt.

The owner handler does not wait for the AI request or a status notice. Shutdown stops intake, drops waiting tasks, lets the bounded active request finish and discards its result, then closes its asynchronous client. Business/voice cleanup runs concurrently with this cleanup. The integration uses a 30-second provider bound to leave room within the existing 45-second container stop grace period.

These are technical per-request and queue limits, not a daily/monthly monetary budget. Business and voice have separate limits. This feature is disabled by default and still requires staged acceptance before being enabled for use.

## Explicit reference context

Personal tasks can use text explicitly saved by the owner with `/context`; see [OWNER_CONTEXT.md](OWNER_CONTEXT.md). The same reference context is supplied to both Luna and Sol. There is no separate per-model reference store. The worker takes a fresh authorized snapshot when a queued task executes. The task remains at most 3500 characters, the context 3000, and combined content 6500; fixed prompt/encoding overhead is additional. The final model selection uses both inputs under the rule above. This adds no automatic memory, tools, document access or Business context. Failed context lookup or input validation does not call the provider or replay the durable task. The AI-task menu page shows whether automatic Sol selection is configured, without checking API access or making an AI request.

## Response validation and refusals

The owner adapter checks the completed response's individual output items before
constructing a reply. It accepts completed assistant messages containing typed,
valid text parts. Typed valid reasoning items may be present, but are ignored and
never sent or logged. Incomplete messages, unknown item/content types, unexpected
tool output and malformed data are rejected. This is an application text-only
contract; an unexpected item is not executed or silently removed from an answer.
The [Responses reference](https://developers.openai.com/api/reference/python/resources/responses/methods/retrieve)
describes the response status and generated output items. Installed OpenAI 3.11.0's
`output_text` convenience property only joins text parts, so it alone cannot
distinguish a refusal from an empty or mixed response.

Message phase is also respected: valid `commentary` text is an intermediate update
and is not included in the final answer. Valid `final_answer` and omitted/null
phase text can be collected. Commentary alone is not a final answer; malformed
commentary is still rejected, and any recognized refusal within it still wins.
These phase meanings are documented in the official
[phase guidance](https://developers.openai.com/api/docs/guides/latest-model?model=gpt-5.5#phase-parameter)
and the installed SDK's `ResponseOutputMessage.phase` type. This application does
not stream intermediate updates or replay assistant messages in later requests.

A recognized refusal, including one alongside text or unknown items, suppresses
the answer. The still-authorized owner's attempt receives terminal status
`provider_refused`, and the bot sends only:

> Модель отказалась выполнять эту задачу. Автоматического повтора не будет.

The provider's refusal explanation is not logged or forwarded. This notice uses
the existing bounded private delivery path and a fresh owner check. If ownership
changes or shutdown starts while the response is pending, the attempt becomes
stale and no refusal notice is delivered. The terminal value uses the existing
unrestricted status column; no schema migration or replay of an old key occurs.

Validation inspects at most 64 output items and 64 content parts per message and
collects at most 3500 raw text characters. The final signature and UTF-16 limit
still apply. These are bounds after SDK parsing, not a hard network/memory cap or
monetary budget. Invalid Unicode can now be rejected at response validation before
the final answer formatter. All task/context routing, provider limits, zero SDK
retries and queue settings remain the same. The refusal notice does not invite a
blind new attempt.
