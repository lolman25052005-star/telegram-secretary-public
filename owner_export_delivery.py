"""Deliver requested export parts only to their verified owner, at most once."""
from io import BytesIO
import time

from owner_chat_exports import ExportError, configured_exports, require


def request_report_exports(owner, guard, *, cutoff=None, store=None):
    store = configured_exports(owner,guard) if store is None else store
    if store is None:
        return []
    require(store.owner_id == owner and guard() is True, 'export_owner_denied')
    return store.request_scheduled(time.time() if cutoff is None else cutoff)


async def deliver_ready_exports(bot, owner, guard, *, store=None, limit=5):
    require(type(limit) is int and 1 <= limit <= 10)
    store = configured_exports(owner,guard) if store is None else store
    if store is None:
        return 0
    require(store.owner_id == owner and guard() is True, 'export_owner_denied')
    sent = 0
    for _ in range(limit):
        require(guard() is True, 'export_owner_denied')
        part = store.claim_part()
        if part is None:
            break
        try:
            require(guard() is True, 'export_owner_denied')
            require(store.delivery_current(part['job_id']), 'export_revoked')
            with BytesIO(part['body']) as stream:
                result = await bot.send_document(chat_id=owner,document=stream,filename=part['filename'],
                    caption='Личная текстовая выгрузка выбранного чата. Медиа не входят в этот файл.',parse_mode=None)
            require(guard() is True, 'export_owner_denied')
            store.finish_part(part['job_id'],part['part'],result_id=getattr(result,'message_id',None))
            if type(getattr(result,'message_id',None)) is not int:
                break
            sent += 1
        except BaseException:
            # Persist uncertainty before propagating cancellation/errors. A
            # failed guard may leave 'sending'; that also cannot be replayed.
            try:
                store.finish_part(part['job_id'],part['part'])
            except Exception:
                pass
            raise
    return sent


async def scheduled_export_delivery(context):
    from business_runtime import configured_owner
    owner = configured_owner()
    def guard():
        return (type(owner) is int and owner > 0 and configured_owner() == owner
                and not context.application.bot_data.get('owner_stopping'))
    if not guard():
        return
    try:
        from owner_contact_sync import apply_contact_snapshot
        apply_contact_snapshot(owner,guard)
    except Exception:
        print('Private contact refresh unavailable; previous directory retained.')
    try:
        await deliver_ready_exports(context.bot,owner,guard)
    except Exception:
        # No source text, IDs, session details or raw SDK errors in diagnostics.
        print('Private export delivery unavailable; uncertain sends are not retried.')
