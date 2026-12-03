"""Explicit owner /context commands, without provider calls or inferred memory."""
import asyncio
import re
import ui

from telegram.ext import CommandHandler, filters

from owner_context import OwnerContextRejected, validate_context
from owner_commands import (check_owner, context_identity, context_store, deliver_owner,
                            ordinary_owner_message, queue_notice)
from owner_tasks import MAX_OWNER_CONTEXT_CHARS, OwnerRequest, SIGNATURE


USAGE = ("Контекст используется только в ваших личных AI-задачах.\n"
         "Откройте «Контекст»: «Изменить» — заменить текст (до 3000 символов), "
         "«Посмотреть» — прочитать, «Удалить» — очистить после подтверждения.\n"
         "Автоматическая память и чтение документов здесь не включены.")


def context_parts(text):
    validate_context(text)
    if len(text) > MAX_OWNER_CONTEXT_CHARS:
        raise OwnerContextRejected("context_command_limit")
    header, footer = "Контекст владельца:\n\n", "\n\n" + SIGNATURE
    budget = 3500 - len((header + footer).encode("utf-16-le")) // 2
    chunks, current, units = [], [], 0
    for char in text:
        width = 2 if ord(char) > 0xffff else 1
        if units + width > budget:
            chunks.append(header + "".join(current) + footer)
            current, units = [], 0
        current.append(char)
        units += width
    if current:
        chunks.append(header + "".join(current) + footer)
    return tuple(chunks)  # At most two parts for 3000 Unicode code points.


def queue_context_parts(application, request, parts, *, display=None):
    if application.bot_data.get("owner_stopping"):
        return
    # Share the existing bounded notice set and its shutdown cancellation.
    tasks = application.bot_data.setdefault("owner_notice_tasks", set())
    if sum(not task.done() for task in tasks) >= 2:
        return
    async def send():
        try:
            for index, part in enumerate(parts):
                if index:
                    await asyncio.sleep(1.05)
                async with asyncio.timeout(10):
                    if display is None:
                        await deliver_owner(application, request, part)
                    elif not await ui.send_menu_text(application, display, part):
                        return
        except Exception:
            pass  # No automatic retry or raw content/exception logging.
    coroutine = send()
    try:
        task = asyncio.create_task(coroutine, name="secretary-owner-context-notice")
    except Exception:
        coroutine.close()
        return
    except BaseException:
        coroutine.close()
        raise
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def perform_owner_context(update, context, action, text=None, *, display=None):
    """Run an explicit action using the authentic ordinary message's ordering ID."""
    application = context.application
    if application.bot_data.get("owner_stopping") or not ordinary_owner_message(update):
        return False
    if await check_owner(update) is not True:
        return False
    request = OwnerRequest(context.bot.id, update.effective_user.id, update.effective_chat.id,
                           update.message.message_id, "")
    if action not in {"set", "show", "clear"}:
        queue_notice(application, request, USAGE)
        return True
    if action == "set":
        try:
            validate_context(text)
            if len(text) > MAX_OWNER_CONTEXT_CHARS:
                raise OwnerContextRejected("context_command_limit")
        except OwnerContextRejected:
            queue_notice(application, request,
                         "Контекст не сохранён. Отправьте непустой текст до 3000 символов.")
            return False
    try:
        store, identity = context_store(), context_identity(request)
        if action in {"set", "clear"}:
            store.initialize(identity)
        if action == "set":
            applied = store.set_command(identity, text, bot_id=request.bot_id, message_id=request.message_id)
            result = (f"Контекст сохранён: {len(text)} символов. Он будет использоваться в личных AI-задачах." if applied else
                      "Эта команда уже обработана либо заменена более новой. Контекст не изменён.")
            queue_notice(application, request, result)
        elif action == "clear":
            applied = store.clear_command(identity, bot_id=request.bot_id, message_id=request.message_id)
            queue_notice(application, request, "Контекст очищен." if applied else
                         "Эта команда уже обработана либо заменена более новой. Контекст не изменён.")
        else:
            text = store.get(identity)
            if text is None:
                queue_notice(application, request, "Контекст пока не задан.\n" + USAGE)
            else:
                try:
                    parts = context_parts(text)
                except OwnerContextRejected:
                    queue_notice(application, request,
                                 "Сохранённый контекст превышает лимит 3000 символов. "
                                 "В разделе «Контекст» выберите «Изменить» или «Удалить».")
                    return True
                queue_context_parts(application, request, parts, display=display)
    except Exception:
        queue_notice(application, request,
                     "Не удалось подтвердить операцию с контекстом. Нажмите «Посмотреть» перед повторением.")
        return False
    return True


async def owner_context_command(update, context):
    if not ordinary_owner_message(update):
        return
    match = re.fullmatch(r"/context(?:@([A-Za-z0-9_]+))?(?:\s(.*))?", update.message.text,
                         re.DOTALL | re.IGNORECASE)
    if match is None or (match[1] and match[1].casefold() != context.bot.username.casefold()):
        return
    arguments = match[2] or ""
    setting = re.fullmatch(r"set\s(.*)", arguments, re.DOTALL)
    await perform_owner_context(update, context, "set" if setting else arguments,
                                setting[1] if setting else None)


def register_context_handler(application):
    application.add_handler(CommandHandler("context", owner_context_command, filters=filters.UpdateType.MESSAGE))
