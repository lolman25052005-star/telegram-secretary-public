"""Owner-only /ask PTB wiring; no credential/client loading at import or registration."""
import asyncio
from dataclasses import dataclass
import math
import os
import re
import sqlite3

from telegram import LinkPreviewOptions
from telegram.ext import CommandHandler, filters

import storage
from ui import check_owner
from owner_api import OwnerProvider
from owner_attempts import OwnerAttemptLedger
from owner_context import OwnerContextIdentity, OwnerContextStore
from owner_tasks import OwnerPolicy, OwnerRequest, OwnerTaskQueue, OwnerTaskRejected, select_model


@dataclass
class OwnerRuntime:
    queue: OwnerTaskQueue
    provider: OwnerProvider


def configured_owner():
    try:
        value = storage.get_setting("owner_user_id")
        return (int(value) if isinstance(value, str) and 0 < len(value) <= 20
                and value.isascii() and value.isdigit() and int(value) > 0 else None)
    except (ValueError, sqlite3.Error):
        return None


def context_identity(request):
    return OwnerContextIdentity(request.user_id, request.chat_id, request.chat_type,
                                request.user_is_bot, business_connection_id=request.business_connection_id)


def context_store():
    return OwnerContextStore(lambda: sqlite3.connect(storage.DB_PATH, timeout=1), configured_owner)


def load_owner_context(request):
    store, identity = context_store(), context_identity(request)
    return store.get(identity)


def load_owner_academic(request, *, max_chars):
    from owner_academic import configured_owner_academic
    return configured_owner_academic(request,configured_owner=configured_owner,max_chars=max_chars)


def policy_from_environment():
    enabled = os.getenv("SECRETARY_OWNER_ASK_ENABLED", "0")
    if enabled not in {"0", "1"}:
        raise OwnerTaskRejected("invalid_owner_policy")
    def integer(name, default):
        value = os.getenv(name, str(default))
        if not re.fullmatch(r"[0-9]{1,5}", value):
            raise OwnerTaskRejected("invalid_owner_policy")
        return int(value)
    try:
        timeout = float(os.getenv("SECRETARY_OWNER_REQUEST_TIMEOUT_SECONDS", "30"))
    except ValueError:
        raise OwnerTaskRejected("invalid_owner_policy") from None
    if not math.isfinite(timeout) or not 5 <= timeout <= 30:
        raise OwnerTaskRejected("invalid_owner_policy")
    return OwnerPolicy(
        enabled=enabled == "1", complex_model=os.getenv("SECRETARY_OWNER_COMPLEX_MODEL", "") or None,
        complex_threshold_chars=integer("SECRETARY_OWNER_COMPLEX_THRESHOLD_CHARS", 2000),
        standard_output_tokens=integer("SECRETARY_OWNER_MAX_OUTPUT_TOKENS", 1024),
        complex_output_tokens=integer("SECRETARY_OWNER_COMPLEX_MAX_OUTPUT_TOKENS", 2048),
        request_timeout=timeout,
    )


def ordinary_owner_message(update):
    message, user, chat = update.message, update.effective_user, update.effective_chat
    owner = configured_owner()
    return (message is not None and message is update.effective_message
            and message.business_connection_id is None and message.sender_business_bot is None
            and user is not None and user.is_bot is False and type(owner) is int
            and user.id == owner and chat is not None and chat.type == "private"
            and chat.id == owner and isinstance(message.text, str))


async def deliver_owner(application, request, text):
    if application.bot_data.get("owner_stopping") or configured_owner() != request.user_id:
        raise OwnerTaskRejected("owner_delivery_forbidden")
    await application.bot.send_message(chat_id=request.chat_id, text=text, parse_mode=None,
                                       link_preview_options=LinkPreviewOptions(is_disabled=True))


def queue_notice(application, request, text):
    if application.bot_data.get("owner_stopping"):
        return
    tasks = application.bot_data.setdefault("owner_notice_tasks", set())
    if sum(not task.done() for task in tasks) >= 2:
        return
    async def send():
        try:
            async with asyncio.timeout(10):
                await deliver_owner(application, request, text)
        except Exception:
            pass  # No automatic retry or raw transport error logging.
    coroutine = send()
    try:
        task = asyncio.create_task(coroutine, name="secretary-owner-notice")
    except Exception:
        coroutine.close()
        return  # A failed notice is not retried and cannot break its caller.
    except BaseException:
        coroutine.close()
        raise
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def report_outcome(application, outcome):
    if outcome.status in {'claude_budget', 'claude_accounting'}:
        request = OwnerRequest(*outcome.key, text='')
        queue_notice(application, request,
            'Лимит Claude с учётом зарезервированных расходов не позволяет новый запрос. Проверьте расходы в приложении.'
            if outcome.status == 'claude_budget' else
            'Учёт расходов Claude требует проверки. Новый запрос остановлен; автоматического повтора не будет.')
    if outcome.status == "processing_limit":
        request = OwnerRequest(*outcome.key, text="")
        queue_notice(application, request,
                     "Сработала защита от повторной обработки или превышения лимита запросов. "
                     "Задача не отправлена ИИ; попробуйте позже.")
    if outcome.status == "provider_refused":
        request = OwnerRequest(*outcome.key, text="")
        queue_notice(application, request,
                     "Модель отказалась выполнять эту задачу. Автоматического повтора не будет.")
    if outcome.status in {"context_rejected", "context_unavailable"}:
        request = OwnerRequest(*outcome.key, text="")
        text = ("Задача не отправлена AI: контекст должен содержать не более 3000 символов, "
                         "а задача вместе с контекстом — не более 6500. Откройте «Контекст» и выберите "
                         "«Изменить» или «Удалить»." if outcome.status == "context_rejected" else
                "Задача не отправлена AI: контекст сейчас недоступен. "
                "Откройте «Контекст» → «Посмотреть», затем создайте новую AI-задачу.")
        queue_notice(application, request, text)
    if outcome.status in {"provider_timeout", "provider_failed", "invalid_answer", "storage_failed"}:
        request = OwnerRequest(*outcome.key, text="")
        queue_notice(application, request,
                     "Не удалось выполнить задачу. Для новой попытки нажмите «AI-задача» и отправьте текст.")
    if not outcome.ledger_recorded:
        print("Owner task durable status unconfirmed; no automatic retry.")


def owner_runtime(application, policy):
    runtime = application.bot_data.get("owner_runtime")
    if runtime is None:
        ledger = OwnerAttemptLedger(lambda: sqlite3.connect(storage.DB_PATH, timeout=1))
        ledger.initialize()
        provider = OwnerProvider(policy)
        queue = OwnerTaskQueue(registered_owner=configured_owner, ledger=ledger, generate=provider,
                               deliver=lambda request, text: deliver_owner(application, request, text),
                               policy=policy, report=lambda outcome: report_outcome(application, outcome),
                               load_context=load_owner_context,load_academic_context=load_owner_academic)
        runtime = OwnerRuntime(queue, provider)
        application.bot_data["owner_runtime"] = runtime
    elif runtime.queue.policy != policy:
        raise OwnerTaskRejected("owner_configuration_changed_restart_required")
    return runtime


async def submit_owner_text(update, context, text):
    """Use a real owner's message identity for command or button-entered task text.

    False permits the menu to keep waiting after invalid input. True means the
    request was handled (including busy/disabled); no automatic resubmission.
    """
    application = context.application
    if application.bot_data.get("owner_stopping") or not ordinary_owner_message(update):
        return False
    # The cheap gate above avoids denial-message network waits for external input.
    if not await check_owner(update):
        return False
    request = OwnerRequest(context.bot.id, update.effective_user.id, update.effective_chat.id,
                           update.message.message_id, text)
    try:
        policy = policy_from_environment()
        if not policy.enabled:
            queue_notice(application, request, "Личные AI-задачи сейчас выключены.")
            return True
        try:
            select_model(request.text, policy)
        except OwnerTaskRejected:
            queue_notice(application, request,
                         "Отправьте непустой текст задачи — не более 3500 символов.")
            return False
        runtime = owner_runtime(application, policy)
        outcome = runtime.queue.submit(request, check_owner_passed=True)
    except Exception:
        queue_notice(application, request, "Личные AI-задачи временно недоступны.")
        return True
    notices = {"busy": "Очередь личных задач заполнена. Попробуйте позже.",
               "duplicate": "Эта задача уже принята. Для новой задачи нажмите «AI-задача» и отправьте новый текст.",
               "storage_unavailable": "Личные AI-задачи временно недоступны."}
    if outcome in notices:
        queue_notice(application, request, notices[outcome])
    return True


async def ask_owner(update, context):
    if not ordinary_owner_message(update):
        return
    match = re.fullmatch(r"/ask(?:@([A-Za-z0-9_]+))?(?:\s(.*))?", update.message.text, re.DOTALL | re.IGNORECASE)
    if match is None or (match[1] is not None and match[1].casefold() != context.bot.username.casefold()):
        return
    await submit_owner_text(update, context, match[2] or "")


def register_owner_handler(application):
    # UpdateType.MESSAGE excludes Business, edited, channel and callback updates.
    application.add_handler(CommandHandler("ask", ask_owner, filters=filters.UpdateType.MESSAGE))


async def stop_owner_runtime(application):
    application.bot_data["owner_stopping"] = True
    notices = tuple(application.bot_data.get("owner_notice_tasks", ()))
    for task in notices:
        task.cancel()
    if notices:
        await asyncio.gather(*notices, return_exceptions=True)
    runtime = application.bot_data.get("owner_runtime")
    if runtime is not None:
        try:
            await runtime.queue.close()
        finally:
            try:
                async with asyncio.timeout(5):
                    await runtime.provider.close()
            except Exception:
                print("Owner client shutdown unconfirmed.")
