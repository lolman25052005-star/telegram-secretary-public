"""Owner-only, durable reply pause. This never stops the control process."""
from contextlib import closing
import math
import sqlite3
import time

import storage

PAUSE = '⏸ Приостановить'
RESUME = '▶️ Включить секретаря'


def enabled():
    try:
        return storage.get_setting('auto_reply_enabled') not in {'0', 'false', 'off'}
    except Exception:
        return False


def suppress_event(sent_at):
    """No replay of inputs admitted during pause, including a restart backlog."""
    try:
        if not enabled():
            return True
        boundary = storage.get_setting('secretary_resumed_at')
        if boundary is None:
            return False
        boundary = float(boundary)
        return (not math.isfinite(boundary) or boundary < 0
                or not math.isfinite(sent_at) or sent_at <= boundary)
    except Exception:
        return True


def apply_control(command, desired, *, now=None):
    from dialog_memory import OwnerCommand
    if (not isinstance(command, OwnerCommand) or type(desired) is not bool
            or any(type(v) is not int or not 0 < v < 2**63 for v in
                   (command.bot_id, command.owner_id, command.chat_id, command.message_id))
            or command.owner_id != command.chat_id):
        return False
    instant = time.time() if now is None else now
    if type(instant) not in (int, float) or not math.isfinite(instant) or instant <= 0:
        return False
    with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        owner = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        if owner is None or owner[0] != str(command.owner_id):
            return False
        db.execute('''CREATE TABLE IF NOT EXISTS secretary_control_commands (
            bot_id INTEGER NOT NULL, owner_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL, PRIMARY KEY(bot_id,owner_id,chat_id))''')
        identity = command.bot_id, command.owner_id, command.chat_id
        row = db.execute('''SELECT message_id FROM secretary_control_commands
            WHERE bot_id=? AND owner_id=? AND chat_id=?''', identity).fetchone()
        if row and row[0] >= command.message_id:
            return False
        db.execute('INSERT OR REPLACE INTO secretary_control_commands VALUES(?,?,?,?)',
                   (*identity, command.message_id))
        previous = db.execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()
        was_enabled = previous is None or previous[0] not in {'0', 'false', 'off'}
        db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',
                   ('auto_reply_enabled', '1' if desired else '0'))
        if desired and not was_enabled:
            db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',
                       ('secretary_resumed_at', str(instant)))
    return True


def apply_web_control(identity, desired, request_id, expected_current, *, now=None):
    """Separate authenticated web claim plus state CAS; no Telegram watermark change."""
    from miniapp_auth import MiniAppCommand, VerifiedMiniAppIdentity, claim_command
    if (not isinstance(identity, VerifiedMiniAppIdentity) or type(desired) is not bool
            or type(expected_current) is not bool):
        return False
    command = MiniAppCommand(identity, request_id)
    if not command.valid():
        return False
    instant = time.time() if now is None else now
    if type(instant) not in (int, float) or not math.isfinite(instant) or instant <= 0:
        return False
    with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        owner = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        if owner is None or owner[0] != str(identity.user_id) or not identity.valid(identity.user_id):
            return False
        if not claim_command(db, command):
            return False
        previous = db.execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()
        was_enabled = previous is None or previous[0] not in {'0', 'false', 'off'}
        if was_enabled != expected_current:
            return False
        db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',
                   ('auto_reply_enabled', '1' if desired else '0'))
        if desired and not was_enabled:
            db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',
                       ('secretary_resumed_at', str(instant)))
    return True


async def perform_control(update, context, enabled, owner_guard=lambda: True):
    import owner_commands
    import ui
    from dialog_memory import OwnerCommand
    def allowed():
        return (owner_guard() and not context.application.bot_data.get('owner_stopping')
                and owner_commands.ordinary_owner_message(update))
    if type(enabled) is not bool or not allowed():
        return False
    identity = update.effective_user.id, context.bot.id, update.effective_chat.id
    if await ui.check_owner(update) is not True or not allowed():
        return False
    if identity != (update.effective_user.id, context.bot.id, update.effective_chat.id):
        return False
    if update.message.text != (RESUME if enabled else PAUSE):
        return False
    try:
        command = OwnerCommand(context.bot.id, update.effective_user.id,
                               update.effective_chat.id, update.message.message_id)
        applied = apply_control(command, enabled)
        if applied:
            runtime = context.application.bot_data.get('business_runtime')
            if runtime is not None:
                # No await between commit and invalidation: old analysis/voice
                # cannot become a valid new reply after a quick resume.
                runtime.reply_control_changed(command.owner_id)
        return applied
    except Exception:
        return False
