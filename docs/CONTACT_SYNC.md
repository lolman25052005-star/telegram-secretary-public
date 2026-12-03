# Account contacts and duplicate cards

This candidate uses the collector's already authorized Telegram account session
for the read-only `contacts.GetContactsRequest(hash=0)` request. No second client,
message body, chat history, contact-add API or Telegram send is needed. Deleted
users, bots, the owner and returned users absent from the contact-ID list are
excluded. The collector rechecks the account owner after the awaited request.

When the private export storage documented in `OWNER_CHAT_EXPORTS.md` is
provisioned, a bounded contact metadata snapshot (maximum 5000 contacts / 2 MiB)
is kept in that same private owner-bound database. It contains only Telegram ID,
display label, username and phone. It is not an academic knowledge source. The
collector fetches contacts every five minutes; the main bot checks this metadata
on its existing 60-second private-export job. The Telegram session stays with the
collector and the main bot's application database stays with the main bot.

Only a snapshot at most 15 minutes old is accepted. Owner identity, private file
checks and the snapshot hash are verified before and inside the contact-directory
transaction. A source change during the operation rolls back the operation.
Repeated imports are idempotent; new contacts appear without starting a Business
conversation. Contact removal from Telegram does not erase local history,
categories, approved names or manually managed cards.

An exact existing Telegram ID updates its own card. An unlinked address-book
card can be linked or merged only when a fresh Telegram contact supplies an exact
full phone matching one unique unlinked card, the current snapshot assigns that
phone to one account, and no other already-bound card has that phone. Normalizing
allows an optional plus and phone separators; it never guesses country prefixes,
matches last digits, or resolves names/usernames. Already-bound different IDs are
never reassigned, even when a phone is recycled or shared.

On a merge the established Telegram card ID is retained, category membership is
unioned, source labels/phones remain available as private aliases, and an explicit
approved address name is preserved. If both cards have different approved names,
both cards remain and receive `merge_conflict=confirmed_name`; the rest of the
sync continues. The owner can correct or clear one explicit name and the next
fresh snapshot can finish the merge. The authenticated manual Telegram picker
uses the same conflict rule instead of silently discarding one choice.

Synchronization never sets `telegram_selected`, creates a Business dialogue,
changes individual grants, or directly grants permission to reply. Existing
stable category permissions continue to apply to the merged same-person card;
category names themselves grant nothing. A merge invalidates pending category
style decisions and prepared drafts in the same transaction.

The owner-only contact screen receives `contact_sync` with the last successful
snapshot date and bounded counts (`updated`, `linked`, `merged`, `ambiguous`,
`conflicts`, `limited`). It receives no raw phone in its list projection. Counts
describe that one sync, not lifetime totals. An absent date does not imply a
completed synchronization. Production data has not been changed by local tests.

Synthetic verification:

```powershell
& '../migrate-personal-20261013/source/.venv/Scripts/python.exe' -X utf8 -m unittest discover -s tests -p test_contact*.py -q
& '../migrate-personal-20261013/source/.venv/Scripts/python.exe' -X utf8 -m unittest discover -s tests -p test_owner_chat_exports.py -q
```

The main-bot test environment skips the actual Telethon contact-response shape
test when collector dependencies are absent. On 2026-10-29 this shape test was
also run successfully with the actual pinned Telethon 1.45.0 in an isolated
`.tools/collector-test` virtual environment. Contact-sync plus owner-export tests
passed all 32 cases without skips; academic collection passed another 22 cases.
`pip check` found no broken collector requirements. These are mocked transport
tests, not live Telegram account/session acceptance.

The optional verification environment was prepared without installing anything
into the existing baseline virtual environment or global Python:

```powershell
& '../migrate-personal-20261013/source/.venv/Scripts/python.exe' -m venv .tools/collector-test
& '.tools/collector-test/Scripts/python.exe' -m pip --isolated install --disable-pip-version-check --index-url https://pypi.org/simple --require-hashes --only-binary=:all: -r requirements-collector-build.lock
& '.tools/collector-test/Scripts/python.exe' -m pip --isolated install --disable-pip-version-check --index-url https://pypi.org/simple --require-hashes --no-build-isolation -r requirements-collector.txt
& '.tools/collector-test/Scripts/python.exe' -m pip check
& '.tools/collector-test/Scripts/python.exe' -B -X utf8 .tools/collector_test_runner.py test_contact_sync.py test_owner_chat_exports.py
& '.tools/collector-test/Scripts/python.exe' -B -X utf8 .tools/collector_test_runner.py test_academic_collection.py
```

The ignored local runner explicitly appends the baseline's `Lib/site-packages`
to `sys.path` for existing bot dependencies such as Windows timezone data; it
does not install into or rewrite that environment. External socket destinations
and DNS are blocked. Windows asyncio's internal loopback socket pair is allowed.
All contact records and databases are synthetic temporary data. No Telegram
client session, API keys, production configuration or actual contact data are
opened during this verification.
