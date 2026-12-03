import asyncio
import html
import os
import sqlite3
import sys
import storage
import ui

from datetime import time
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

from telegram import LinkPreviewOptions, Update
from telegram.error import InvalidToken, BadRequest, Forbidden
from telegram.constants import ParseMode

from telegram.ext import (
    Application,
    BusinessConnectionHandler,
    BusinessMessagesDeletedHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import TELEGRAM_BOT_TOKEN
from runtime_health import HealthReportingBot, reset_health
from media_archive import archive_media
from business_runtime import BusinessRuntime, configured_owner
from summary_runtime import SummaryRuntime
from owner_export_delivery import request_report_exports, scheduled_export_delivery
import owner_journal
from summary_synthesis import synthesize_topics, close_summary_client
from owner_commands import register_owner_handler, stop_owner_runtime
from owner_contacts import register_contact_handlers, start_contact_picker
from owner_drafts import register_draft_handlers, stop_draft_tasks
from owner_context_commands import register_context_handler
from owner_menu import (register_menu_handler, stop_google_menu, admit_google_voice,
                        current_google_voice, process_google_voice_text)
from google_runtime import start_google, stop_google, current_service
from calendar_business import BusinessCalendar
from xai_runtime import grok_ready
from dialog_memory import DialogStore
from dialog_commands import stop_dialog_exports
from change_notifications import (NotificationIdentity, NotificationAuthorizationLost, SIGNATURE,
                                  change_parts, deliver_change_notification)
from analysis_notifications import SUMMARY_TITLE, important_parts, summary_parts

from ui import (
    check_owner,
    authorize_control,
    collapsed_keyboard,
    menu_reply,
    help_command,
    register_commands,
    show_menu,
    status_command,
)

from storage import (
    initialize_storage,
    set_setting,
    get_setting,
    save_message,
    get_message,
    get_voice_transcript,
    update_message_text,
    mark_deleted,
    get_unsummarized_messages,
    mark_summarized,
    last_report_at,
    complete_summary_report,
)


MOSCOW = ZoneInfo("Europe/Moscow")


def get_notification_chat_id():
    value = get_setting(
        "notification_chat_id"
    )

    if not value:
        return None

    return int(value)


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not await authorize_control(update):
        return

    if await start_contact_picker(update, context):
        return

    chat_id = update.effective_chat.id

    set_setting(
        "notification_chat_id",
        chat_id,
    )

    await menu_reply(
        update, context,
        "Чат подключён для важных уведомлений и сводок.\n\n"
        "Нажмите «☰ Открыть меню», чтобы выбрать функцию.",
        reply_markup=collapsed_keyboard(), ephemeral=True,
    )


async def testnotify(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not await check_owner(update):
        return

    chat_id = get_notification_chat_id()

    if not chat_id:
        await update.message.reply_text(
            "Нажмите «🔔 Уведомления» → «Подключить здесь»."
        )
        return

    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            "<b>ТЕСТ УВЕДОМЛЕНИЯ</b>\n\n"
            "<b>Статус:</b> работает."
        ),
        parse_mode=ParseMode.HTML,
    )


async def transcribe_audio(data, audio_info):
    from ai import transcribe_voice
    return await transcribe_voice(data, audio_info)


async def close_transcription():
    from ai import close_voice_client
    await close_voice_client()


async def analyze_business_message(text):
    from ai import analyze_message_async
    return await analyze_message_async(text)


async def analyze_business_dialog(request):
    from ai import analyze_dialog_async
    return await analyze_dialog_async(request)


async def describe_business_image(jpeg):
    from ai import describe_image
    return await describe_image(jpeg)


class VoiceTextRetention:
    """Local cleanup is best effort; it never turns saved text into an ASR failure."""
    def _run(self, operation, *key):
        import sqlite3
        import time as wall_time
        import storage
        import media_archive
        import text_archive
        kwargs = dict(connect=lambda: sqlite3.connect(storage.DB_PATH),
                      media_dir=media_archive.MEDIA_DIR)
        if operation not in {'discard_transcribed_voice', 'discard_failed_speech_archive'}:
            kwargs['now'] = wall_time.time()
        try:
            return getattr(text_archive, operation)(*key, **kwargs)
        except Exception:
            print('Voice archive cleanup unavailable; saved transcript retained.')
            return None

    def register(self, *key):
        return self._run('register_new_voice_archive', *key)

    def discard(self, *key):
        return self._run('discard_transcribed_voice', *key)

    def discard_failed(self, *key):
        return self._run('discard_failed_speech_archive', *key)

    def prune(self):
        return self._run('prune_expired_voice_archives')


async def close_business_analysis():
    from ai import close_business_client
    await close_business_client()


def business_runtime(context):
    runtime = context.application.bot_data.get("business_runtime")
    if runtime is None:
        memory = context.application.bot_data.get('dialog_store')
        from privacy_vault import PrivacyVault
        from personalization import PersonalizationStore
        from archive_history import HumanChatMapping, archived_context
        import sqlite3
        import storage
        def archive_context(snapshot, text, *, before_message_id=None):
            key = snapshot.key
            return archived_context(mapping=HumanChatMapping(key.owner_id, key.chat_id, key.connection_id, True),
                query=text, max_chars=1500, before_message_id=before_message_id,
                connect=lambda: sqlite3.connect(storage.DB_PATH),
                owner_guard=lambda: configured_owner() == key.owner_id)
        def academic_context(snapshot, text, *, history=()):
            from academic_integration import build_academic_context
            return build_academic_context(snapshot, text, memory,
                lambda: configured_owner() == snapshot.key.owner_id, history=history)
        def academic_prepare(key):
            from academic_integration import configured_store, prepare_academic_memory
            store = configured_store(key.owner_id, lambda: configured_owner() == key.owner_id)
            return prepare_academic_memory(store, memory, key)
        def person_context(snapshot, text):
            from person_memory import build_person_memory
            return build_person_memory(snapshot, text,
                connect=lambda: sqlite3.connect(storage.DB_PATH),
                owner_guard=lambda: configured_owner() == snapshot.key.owner_id)
        from image_pipeline import ImageService, ImagePolicy
        from video_understanding import VideoUnderstanding
        async def describe_video(frames):
            from ai import describe_video_frames
            return await describe_video_frames(frames)
        from image_runtime import archived_image_bytes
        image_service = ImageService(describe=describe_business_image, download=archived_image_bytes,
            policy=ImagePolicy(enabled=True)) if memory is not None else None
        from teacher_runtime import make_route
        runtime = BusinessRuntime(analyze_async=analyze_business_message, image_service=image_service,
                                  teacher_route=make_route(context.application) if memory is not None else None,
                                  business_speech=context.application.bot_data.get('business_speech'),
                                  video_understanding=VideoUnderstanding(describe_video) if memory is not None else None,
                                  calendar_reply=BusinessCalendar(lambda: current_service(context.application)),
                                  memory=memory, analyze_dialog=analyze_business_dialog,
                                  privacy=PrivacyVault() if memory is not None else None,
                                  personalization=PersonalizationStore() if memory is not None else None,
                                  archive_retrieval=archive_context if memory is not None else None,
                                  person_retrieval=person_context if memory is not None else None,
                                  academic_retrieval=academic_context if memory is not None else None,
                                  academic_prepare=academic_prepare if memory is not None else None,
                                  academic_history=memory is not None,
                                  archive_speech=memory is not None,
                                  voice_retention=VoiceTextRetention() if memory is not None else None,
                                  close_analyze=close_business_analysis, archive=archive_media,
                                  notify=notify_important_message,
                                  edited=process_edited_business_message,
                                  deleted=process_deleted_business_messages,
                                  transcribe=transcribe_audio, close_transcribe=close_transcription)
        context.application.bot_data["business_runtime"] = runtime
    return runtime


async def stop_business_runtime(application):
    runtime = application.bot_data.get("business_runtime")
    if runtime is not None:
        await runtime.close()


async def stop_summary_runtime(application):
    application.bot_data["summary_stopping"] = True
    runtime = application.bot_data.get("summary_runtime")
    if runtime is not None:
        await runtime.close()
    await close_summary_client()


async def stop_all_runtimes(application):
    # Invalidate screens first; settle writes before closing their HTTP client.
    application.bot_data['owner_stopping'] = True
    from runtime_health import stop_health_monitor
    await stop_health_monitor(application)
    await stop_draft_tasks(application)
    voice = application.bot_data.get('owner_calendar_voice_runtime')
    if voice is not None:
        await voice.shutdown()
    await stop_google_menu(application)
    from miniapp_server import stop_miniapp
    await stop_miniapp(application)
    await stop_google(application)
    results = await asyncio.gather(stop_business_runtime(application), stop_owner_runtime(application),
                                   stop_summary_runtime(application),
                                   stop_dialog_exports(application),
                                   return_exceptions=True)
    if any(isinstance(result, BaseException) for result in results):
        print("Background runtime shutdown unconfirmed.")


async def initialize_optional_integrations(application):
    owner = configured_owner()
    if type(owner) is int and owner > 0:
        from contact_directory import ContactDirectory
        ContactDirectory().initialize(owner)
        from privacy_vault import PrivacyVault
        PrivacyVault().initialize(owner)
        from personalization import PersonalizationStore
        PersonalizationStore().initialize(owner)
        from file_service import initialize_file_library
        initialize_file_library(owner)
        owner_journal.best_effort(owner_journal.recover, owner,
            guard=lambda: configured_owner() == owner)
    await register_commands(application)
    from business_speech import initialize_business_speech
    initialize_business_speech(application)
    await start_google(application)
    from miniapp_server import start_miniapp
    from types import SimpleNamespace
    await start_miniapp(application, summary_callback=lambda owner: submit_summary(
        SimpleNamespace(application=application, bot=application.bot), expected_owner=owner))
    from runtime_health import start_health_monitor
    await start_health_monitor(application)


def initialize_owner_calendar_voice(application):
    import os
    import sqlite3
    import storage
    from owner_calendar_voice import (OwnerCalendarVoiceLedger, OwnerCalendarVoicePolicy,
                                     OwnerCalendarVoiceRuntime, register_owner_calendar_voice)
    if (os.getenv('SECRETARY_GOOGLE_ENABLED', '0') != '1'
            or os.getenv('SECRETARY_VOICE_ENABLED', '0') != '1'
            or os.getenv('SECRETARY_ENV') not in {'staging', 'production'}):
        return
    ledger = OwnerCalendarVoiceLedger(lambda: sqlite3.connect(storage.DB_PATH))
    ledger.initialize()
    runtime = OwnerCalendarVoiceRuntime(ledger=ledger, configured_owner=configured_owner,
        transcribe=transcribe_audio, admit=admit_google_voice, current=current_google_voice,
        process_text=process_google_voice_text, policy=OwnerCalendarVoicePolicy(enabled=True))
    register_owner_calendar_voice(application, runtime)


async def business_connection_handler(update, context):
    business_runtime(context).connection_changed(update.business_connection)


async def business_message_handler(update, context):
    business_runtime(context).submit("message", update, context)


async def edited_business_message_handler(update, context):
    business_runtime(context).submit("edit", update, context)


async def deleted_business_messages_handler(update, context):
    business_runtime(context).submit("delete", update, context)


_CURRENT_NOTIFICATION_OWNER = object()
SUMMARY_VALIDATION_SECONDS = 15
SUMMARY_LOOKUP_SECONDS = 15


def notification_guard(expected_owner=_CURRENT_NOTIFICATION_OWNER, owner_guard=None):
    """Capture one private owner; never resolve a new destination after an await."""
    if expected_owner is _CURRENT_NOTIFICATION_OWNER:
        expected_owner = configured_owner()

    def current():
        try:
            return (type(expected_owner) is int and 0 < expected_owner < 2**63
                    and get_setting("owner_user_id") == str(expected_owner)
                    and get_setting("notification_chat_id") == str(expected_owner)
                    and (owner_guard is None or owner_guard() is True))
        except Exception:
            return False
    return expected_owner, current


def require_notification(guard):
    if not guard():
        raise NotificationAuthorizationLost


async def send_analysis_parts(context, chat_id, parts, *, guard):
    for index, part in enumerate(parts):
        require_notification(guard)
        if index:
            await asyncio.sleep(1.05)
        require_notification(guard)
        # Already-started sends cannot be recalled. No retry after uncertainty.
        await context.bot.send_message(
            chat_id=chat_id, text=part, parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        require_notification(guard)


async def notify_important_message(message, analysis, context, *,
                                   expected_owner, owner_guard):
    if not callable(owner_guard):
        return
    owner, guard = notification_guard(expected_owner, owner_guard)
    if analysis.importance <= 6 or not guard():
        return
    source_id=getattr(message,'message_id',None)
    source_chat=getattr(getattr(message,'chat',None),'id',None)
    connection=getattr(message,'business_connection_id',None)
    if (type(source_id) is not int or source_id<=0 or type(source_chat) is not int or source_chat<=0
            or (connection is not None and (not isinstance(connection,str) or not 0<len(connection)<=256))):
        return 'error'
    parts = important_parts(message.from_user, analysis,source_message_id=source_id,owner_controls=True)
    try:
        entry=owner_journal.begin_notice(owner,f'important:{connection or "private"}:{source_chat}:{source_id}',guard=guard)
    except Exception:
        # Do not send untracked duplicates during a persistence outage. This
        # fixed diagnostic contains no source text, names, account or key data.
        print('Important notification admission unavailable; delivery not attempted.')
        return 'error'
    if entry is None:
        return 'already_attempted'
    outcome = 'uncertain'
    try:
        if entry:
            owner_journal.ready(owner, entry, parts, guard=guard)
            if not owner_journal.admit_delivery(owner, entry, f'{connection or "private"}:{source_chat}', guard=guard):
                outcome = 'unavailable'
                return outcome
        await send_analysis_parts(context, owner, parts, guard=guard)
        outcome = 'delivered'
    except (BadRequest, Forbidden):
        outcome = 'error'
        raise
    finally:
        if entry:
            owner_journal.best_effort(owner_journal.finish, owner, entry, outcome, guard=guard)
    return outcome


async def process_edited_business_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *, expected_owner, owner_guard,
):
    if not callable(owner_guard):
        return
    owner, guard = notification_guard(expected_owner, owner_guard)
    message = update.edited_business_message

    if message is None:
        return

    archived = get_message(
        message.chat.id,
        message.message_id,
    )

    #
    # Мы архивируем только сообщения
    # других пользователей.
    #
    if (archived is None or archived["business_connection_id"] != message.business_connection_id
            or archived["sender_id"] != message.from_user.id or archived["deleted"]):
        return

    old_text = (
        archived["current_text"]
        or "[текст отсутствует]"
    )

    new_text = (
        message.text
        or message.caption
        or "[текст отсутствует]"
    )

    if old_text == new_text:
        return

    update_message_text(
        message.chat.id,
        message.message_id,
        new_text,
    )

    if guard():
        await notify_archived_change(context, owner, "edit", archived,
                                     message.chat.id, message.message_id,
                                     before=old_text, after=new_text, guard=guard)


async def notify_archived_change(context, notification_chat_id, kind, archived,
                                 source_chat_id, source_message_id, *, guard, before=None, after=None):
    transcript = (get_voice_transcript(archived["business_connection_id"], source_chat_id,
                                      source_message_id) if kind == "delete" else None)
    voice_text_only = (archived["media_type"] in {'voice', 'video_note', 'video'} and not archived["media_path"]
                       and bool(transcript))
    entry = owner_journal.best_effort(owner_journal.begin, notification_chat_id, kind, guard=guard)
    def build_parts():
        identity = NotificationIdentity(archived["sender_id"], archived["sender_name"],
                                        archived["username"], source_chat_id, source_message_id)
        parts = change_parts(kind, identity, before=before, after=after,
                            text=archived["current_text"], transcript=transcript,
                            media_missing=bool(archived["media_type"] in {
                                "voice", "video_note", "photo", "video", "audio", "document"
                            } and not archived["media_path"]
                                and not (archived["media_type"] in {'voice', 'video_note', 'video'} and transcript)))
        if entry:
            owner_journal.best_effort(owner_journal.ready, notification_chat_id, entry, parts, guard=guard)
        return parts

    async def send_html(part):
        require_notification(guard)
        await context.bot.send_message(chat_id=notification_chat_id, text=part,
                                       parse_mode=ParseMode.HTML,
                                       link_preview_options=LinkPreviewOptions(is_disabled=True))

    async def send_media():
        require_notification(guard)
        result = await send_archived_media(context, notification_chat_id,
                                            archived["media_type"], archived["media_path"])
        require_notification(guard)
        return result

    outcome = 'uncertain'
    try:
        result = await deliver_change_notification(
            build_parts=build_parts, send_html=send_html,
            send_media=send_media if kind == "delete" and archived["media_type"] and not voice_text_only else None,
            guard=guard,
        )
        if result.complete:
            outcome = 'delivered'
    finally:
        if entry:
            owner_journal.best_effort(owner_journal.finish, notification_chat_id, entry, outcome, guard=guard)
    if not result.complete:
        # A timed-out send may already have reached Telegram. Do not retry it.
        print("Archive notification delivery incomplete; no automatic retry.")
    return result



async def send_archived_media(
    context,
    chat_id,
    media_type,
    media_path,
):
    if (
        not media_type
        or not media_path
    ):
        return False

    path = Path(media_path)

    if not path.is_file():
        return False

    with path.open("rb") as file:

        if media_type == "voice":
            await context.bot.send_voice(
                chat_id=chat_id,
                voice=file,
                caption="Удалённое голосовое сообщение",
            )

        elif media_type == "video_note":
            await context.bot.send_video_note(
                chat_id=chat_id,
                video_note=file,
            )

        elif media_type == "photo":
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=file,
                caption="Удалённая фотография",
            )

        elif media_type == "video":
            await context.bot.send_video(
                chat_id=chat_id,
                video=file,
                caption="Удалённое видео",
            )

        elif media_type == "audio":
            await context.bot.send_audio(
                chat_id=chat_id,
                audio=file,
                caption="Удалённое аудио",
            )

        elif media_type == "document":
            await context.bot.send_document(
                chat_id=chat_id,
                document=file,
                caption="Удалённый файл",
            )
        else:
            return False
    return True


async def process_deleted_business_messages(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *, expected_owner, owner_guard,
):
    if not callable(owner_guard):
        return
    owner, guard = notification_guard(expected_owner, owner_guard)
    deleted = update.deleted_business_messages

    if deleted is None:
        return

    for message_id in deleted.message_ids:

        archived = get_message(
            deleted.chat.id,
            message_id,
        )

        if (archived is None or archived["business_connection_id"] != deleted.business_connection_id
                or archived["deleted"]):
            continue

        mark_deleted(
            deleted.chat.id,
            message_id,
        )

        # Archive every matching deletion even after delivery authorization ends.
        # This branch starts no further network request and never retargets it.
        if not guard():
            continue

        await notify_archived_change(context, owner, "delete", archived,
                                     deleted.chat.id, message_id, guard=guard)



async def verified_summary_rows(context, rows, owner, guard):
    """One lookup per connection, one active request, one invocation-local budget.

    The cooperative deadline covers connection validation only, not Telegram
    delivery. Previously verified rows may be used; all others remain pending.
    """
    checked, allowed = set(), set()
    deadline = monotonic() + SUMMARY_VALIDATION_SECONDS
    try:
        async with asyncio.timeout(SUMMARY_VALIDATION_SECONDS):
            for row in rows:
                require_notification(guard)
                if monotonic() >= deadline:
                    break
                connection_id = row["business_connection_id"]
                if not isinstance(connection_id, str) or not connection_id or connection_id in checked:
                    continue
                checked.add(connection_id)
                # Yield even with an immediate injected lookup; no row-sized task fan-out.
                await asyncio.sleep(0)
                require_notification(guard)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                try:
                    connection = await asyncio.wait_for(
                        context.bot.get_business_connection(connection_id),
                        min(SUMMARY_LOOKUP_SECONDS, remaining))
                except Exception:
                    require_notification(guard)
                    continue
                require_notification(guard)
                # A provider can suppress cancellation; drain it, but reject a late result.
                if monotonic() >= deadline:
                    break
                user = getattr(connection, "user", None)
                if (getattr(connection, "id", None) == connection_id
                        and getattr(connection, "is_enabled", None) is True
                        and type(getattr(user, "id", None)) is int and user.id == owner
                        and getattr(user, "is_bot", None) is False):
                    allowed.add(connection_id)
    except TimeoutError:
        pass  # Unverified rows are deliberately not marked or retried here.
    require_notification(guard)
    return [row for row in rows if row["business_connection_id"] in allowed]


def unavailable_summary_part(*, partial):
    text = ("Часть сообщений пока недоступна для сводки." if partial else
            "Есть новые сообщения, но они пока недоступны для сводки.")
    return f"<b>{SUMMARY_TITLE}</b>\n\n{text}\n\n{SIGNATURE}"


async def send_summary(context: ContextTypes.DEFAULT_TYPE, *,
                       expected_owner=_CURRENT_NOTIFICATION_OWNER, owner_guard=None):
    owner, guard = notification_guard(expected_owner, owner_guard)
    if not guard():
        return
    entry = owner_journal.best_effort(owner_journal.begin, owner, 'summary', guard=guard)
    outcome = 'unavailable'
    try:
        # The separate collector fills bounded private snapshots asynchronously.
        # A slow/full history import cannot block the incoming-message report.
        try:
            request_report_exports(owner, guard)
        except Exception:
            print('Private export snapshot was not queued; ordinary summary continues.')
        rows = get_unsummarized_messages()
        included = await verified_summary_rows(context, rows, owner, guard) if rows else []
        report = None
        if rows and not included:
            parts = (unavailable_summary_part(partial=False),)
        else:
            topics = await synthesize_topics(included, owner_guard=guard)
            require_notification(guard)
            if included:
                from report_documents import build_summary_report
                report = build_summary_report(included, owner_id=owner, topics=topics,
                                              since=last_report_at(owner))
                parts = ('📋 Отчёт о переписках готов. Полный текст сообщений — в приложенном файле.',)
            else:
                parts = summary_parts(included, topics)
            if len(included) < len(rows):
                parts += (unavailable_summary_part(partial=True),)
        if entry:
            owner_journal.best_effort(owner_journal.ready, owner, entry, parts, guard=guard)
        outcome = 'uncertain'
        if report is not None:
            require_notification(guard)
            await context.bot.send_document(chat_id=owner, document=report.content,
                filename=report.filename, caption=parts[0], parse_mode=None)
            require_notification(guard)
            if len(parts) > 1:
                await send_analysis_parts(context, owner, parts[1:], guard=guard)
        else:
            await send_analysis_parts(context, owner, parts, guard=guard)
        # Includes the unavailable notice: every part and final local guard must pass.
        require_notification(guard)
        if report is not None:
            complete_summary_report(owner, included, report.created_at)
        outcome = 'delivered'
    except NotificationAuthorizationLost:
        return
    finally:
        if entry:
            owner_journal.best_effort(owner_journal.finish, owner, entry, outcome, guard=guard)


def submit_summary(context, *, expected_owner):
    application = context.application
    if application.bot_data.get("summary_stopping"):
        return "closing"
    owner, guard = notification_guard(expected_owner)
    if not guard():
        return "unauthorized"
    runtime = application.bot_data.get("summary_runtime")
    if runtime is None:
        runtime = SummaryRuntime(send_summary)
        application.bot_data["summary_runtime"] = runtime
    return runtime.submit(context, expected_owner=owner)


async def scheduled_summary(context: ContextTypes.DEFAULT_TYPE):
    # JobQueue and manual requests use one admission slot and no waiting queue.
    submit_summary(context, expected_owner=configured_owner())


async def manual_summary(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    expected_owner = configured_owner()
    if not await check_owner(update):
        return

    submit_summary(context, expected_owner=expected_owner)


def main():
    reset_health()
    print(
        "Запускаю AI помощника Виктора..."
    )

    initialize_storage()
    from abuse_limits import initialize_runtime_limits
    initialize_runtime_limits()

    application = (
        Application.builder()
        .bot(HealthReportingBot(TELEGRAM_BOT_TOKEN))
        .post_init(initialize_optional_integrations)
        .post_stop(stop_all_runtimes)
        .build()
    )

    application.bot_data['dialog_store'] = DialogStore()
    from teacher_runtime import register as register_teacher_cases
    register_teacher_cases(application,business_runtime)
    register_draft_handlers(application, connect=lambda: sqlite3.connect(storage.DB_PATH, timeout=1),
                            ui_facade=ui)
    register_contact_handlers(application, connect=lambda: sqlite3.connect(storage.DB_PATH, timeout=1),
                              ui_facade=ui)
    register_owner_handler(application)
    register_context_handler(application)
    register_menu_handler(application, start=start, testnotify=testnotify, summary=manual_summary,
                          grok_ready=grok_ready)
    initialize_owner_calendar_voice(application)

    application.add_handler(
        CommandHandler(
            "start",
            start,
            filters=filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE,
        )
    )

    application.add_handler(
        CommandHandler(
            "testnotify",
            testnotify,
            filters=filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE,
        )
    )

    application.add_handler(
        CommandHandler(
            "summary",
            manual_summary,
            filters=filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE,
        )
    )

    application.add_handler(
        CommandHandler(
            "menu",
            show_menu,
            filters=filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE,
        )
    )

    application.add_handler(
        CommandHandler(
            "status",
            status_command,
            filters=filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE,
        )
    )

    application.add_handler(
        CommandHandler(
            "help",
            help_command,
            filters=filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE,
        )
    )

    application.add_handler(
        BusinessConnectionHandler(
            business_connection_handler
        )
    )

    application.add_handler(
        MessageHandler(
            filters.UpdateType.BUSINESS_MESSAGE,
            business_message_handler,
        )
    )

    application.add_handler(
        MessageHandler(
            filters.UpdateType.EDITED_BUSINESS_MESSAGE,
            edited_business_message_handler,
        )
    )

    application.add_handler(
        BusinessMessagesDeletedHandler(
            deleted_business_messages_handler
        )
    )

    if os.getenv('OWNER_CHAT_EXPORT_PATH'):
        application.job_queue.run_repeating(
            scheduled_export_delivery, interval=60, first=30, name='owner_private_export_delivery',
        )

    application.job_queue.run_daily(
        scheduled_summary,
        time=time(
            6,
            0,
            tzinfo=MOSCOW,
        ),
        name="summary_0600",
    )

    application.job_queue.run_daily(
        scheduled_summary,
        time=time(
            15,
            0,
            tzinfo=MOSCOW,
        ),
        name="summary_1500",
    )

    application.job_queue.run_daily(
        scheduled_summary,
        time=time(
            21,
            0,
            tzinfo=MOSCOW,
        ),
        name="summary_2100",
    )

    print("AI помощник запущен.")
    print(
        "Сводки: 06:00 / 15:00 / 21:00 Москва"
    )

    application.run_polling(
        allowed_updates=Update.ALL_TYPES
    )


def run():
    try:
        main()
    except InvalidToken:
        # PTB can include the rejected token in InvalidToken's exception text.
        print("Telegram rejected the bot credentials. Check the configured secret.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
