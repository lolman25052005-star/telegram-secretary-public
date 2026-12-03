"""Local speech measurements only: no message bodies, paid calls or permissions."""
import re
import statistics


STYLE_PROFILE_VERSION = 'owner-calibration-20261112-v3'
# Desired language traits from the owner's explicit fictional-situation answers.
# Numeric observations from authenticated archive matches are supplied separately.
DESIRED_STYLE_TRAITS = {
    'friendly': 'В живом диалоге часто хватает короткой реакции. Если есть вторая мысль, добавь её следующей короткой фразой в том же сообщении. На понятный вопрос ответь сразу. Если человеку тяжело, отзовись на конкретное переживание',
    'business': 'Приветливо и прямо. Начни с того, что уже ясно, затем добавь условие или один недостающий вопрос. Деловое объяснение может быть длиннее обычной реплики. «Думаю, смогу помочь, если…» уместно лишь при известной готовности',
    'formal': 'Вежливо и полными предложениями. «К сожалению…» и извинение уместны при подтверждённой ошибке. Если основания требования неизвестны, уточни документ и пункт. Следующий шаг только в пределах полномочий',
    'organizer': 'В группе уместно «Ребята», в личке обратись к человеку. Что происходит, когда и где, затем что требуется от собеседника. Называй только известные детали. При переносе занятия выясни, у кого накладка, если этого ещё не сказали',
    'flirt': 'Только вручную. Поддержи взаимный интерес короткой репликой. При уместном комплименте допустимо «Взаимно)». При явном предложении прогулки ненавязчиво спроси о свободном дне. Конкретное время согласует Виктор',
    'troll': 'Только вручную. Ответь короткой иронией по поводу самой шутки. При взаимном стёбе допустимо преувеличение. Интенсивность и мат задаются отдельно. При просьбе прекратить сразу перейди к спокойной теме. Семья и уязвимости исключены',
}

# Short owner-calibrated speech moves can guide the ordinary auto mode before
# the semantic style is known. Special modes have separate manual activation.
AUTO_SPEECH_MOVES = {
    'friendly': 'В личке одна короткая мысль за фразой. Откликнись на последнюю новость; если другу тяжело, ответь именно на то, что случилось',
    'business': 'Сначала суть, затем условие или вопрос. Объяснение может занять несколько фраз. Используй детали из предыдущих реплик',
    'formal': 'Уважительное обращение в начале нового разговора, дальше конкретный ответ. Извинение только при подтверждённой ошибке',
    'organizer': 'В личке сразу к делу. Для группы уместно «Ребята», затем что и когда нужно сделать. Детали можно вынести на следующую строку',
}


_EMOJI_CHARS = (r'\U0001f000-\U0001faff\u2600-\u26ff\u2700-\u27bf'
                r'\u203c\u2049\u2122\u2139\u2194-\u2199\u21a9\u21aa'
                r'\u231a\u231b\u2328\u23cf\u23e9-\u23f3\u23f8-\u23fa'
                r'\u24c2\u25aa\u25ab\u25b6\u25c0\u25fb-\u25fe\u2934\u2935'
                r'\u2b05-\u2b07\u2b1b\u2b1c\u2b50\u2b55\u3030\u303d\u3297\u3299')
_EMOJI = re.compile(r'(?:[0-9#*]\ufe0f?\u20e3|['+_EMOJI_CHARS+r'](?:[\ufe0e\ufe0f\u200d]|['+_EMOJI_CHARS+r'])*)')
_ABBREVIATION = re.compile(r'(?:\b(?:т\s*\.\s*[дпек]|др|руб|ул|им|г|см|млн|тыс|мин|проф|доц|стр|рис|табл|ч|сек|e\s*\.\s*g|i\s*\.\s*e|etc)|\b[А-ЯЁA-Z])\.$',re.I)
_PROTECTED_SPAN = re.compile(r'(https?://\S+|www\.\S+|`+[^`]*`+)', re.I)
_RESOURCE_END = re.compile(r'\b[\w-]+(?:\.[\w-]+)*\.[^\W\d_]{2,}(?:[/#?]\S*)?\.$')
_STRUCTURED_LINE = re.compile(r'^\s*(?:>|#{1,6}\s|[-*+]\s|\d+(?:\.\d+)*[.)](?:\s|$))')
_NAME_WORD = re.compile(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*", re.UNICODE)
_PATRONYMIC = re.compile(r'[А-ЯЁа-яё]+(?:ович|евич|ич|овна|евна|ична)$', re.I)
_SURNAME = re.compile(r'[А-ЯЁа-яё-]+(?:ов|ев|ёв|ин|ын|ова|ева|ёва|ина|ына|ский|ская|цкий|цкая|ко)$', re.I)


_GREETING = r'(?:привет(?:ик)?|здравствуй(?:те)?|добрый (?:день|вечер)|доброе утро)'
_ADDRESS = r'(?:бро|брат)'
_SOCIAL_SEPARATOR = re.compile(r'[\s!?.,…()]+')


def short_social_intent(text):
    """Whole-turn greetings, check-ins and thanks. Mixed requests retain their full text."""
    if not isinstance(text, str) or not 0 < len(text) <= 160 or any(char.isdecimal() for char in text):
        return None
    value = _SOCIAL_SEPARATOR.sub(' ', _EMOJI.sub(' ', text).casefold().replace('ё', 'е')).strip()
    if re.fullmatch(r'(?:(?:' + _GREETING + '|' + _ADDRESS + r') ){0,2}'
                    r'(?:как (?:твои |у тебя )?дела|как ты|как (?:твое )?настроение)', value):
        return 'checkin'
    if re.fullmatch(r'(?:' + _ADDRESS + ' )?' + _GREETING + '(?: ' + _ADDRESS + ')?', value):
        return 'greeting'
    if re.fullmatch(r'(?:спасибо(?: (?:большое|огромное))?|(?:большое|огромное) спасибо|благодарю)', value):
        return 'thanks'
    return None


def salutation_name(approved_name, *, formal=False):
    """Presentation only; never change the owner field, identity or permissions.

    One/two words are already an owner's chosen form. Only conventional Russian
    three-part names with a distinct patronymic and surname have an automatic
    shorter form. Ambiguous names remain valid stored data but are omitted from
    deterministic fallback replies. No dictionaries, name matching or nicknames.
    """
    if not isinstance(approved_name, str) or not 1 <= len(approved_name) <= 80:
        return ''
    value=approved_name.strip()
    strict=re.fullmatch(r'(?:только|строго)\s*:\s*(.+)',value,re.I)
    if strict:
        value=strict[1].strip()
    parts=value.split()
    if not 1 <= len(parts) <= 4 or not all(_NAME_WORD.fullmatch(part) for part in parts):
        return ''
    if strict or len(parts)<=2:
        return value
    if len(parts)!=3:
        return ''
    patronymics=[i for i,part in enumerate(parts) if _PATRONYMIC.fullmatch(part)]
    if patronymics==[2] and _SURNAME.fullmatch(parts[0]):
        given,patronymic=parts[1],parts[2]
    elif patronymics==[1] and _SURNAME.fullmatch(parts[2]):
        given,patronymic=parts[0],parts[1]
    else:
        return ''
    # Surname-like words can also be real given names. Do not choose a role by
    # position alone when both candidates fit; an explicit short form still works.
    if _SURNAME.fullmatch(given):
        return ''
    return given+' '+patronymic if formal else given


def format_owner_reply(text, *, keep_emoji=False):
    """Owner's explicit defaults; preserve code, links, decimals and abbreviations."""
    if not isinstance(text, str):
        return text
    lines, code = [], False
    short_reply = len(text.strip()) <= 280
    for line in text.split('\n'):
        if line.lstrip().startswith(('```', '~~~')):
            code = not code
            lines.append(line)
            continue
        if code or line.startswith(('    ', '\t')):
            lines.append(line)
            continue
        spans = _PROTECTED_SPAN.split(line.rstrip())
        if not keep_emoji:
            spans[::2] = [_EMOJI.sub('', part) for part in spans[::2]]
        line = ''.join(spans).rstrip()
        # Only trim a period in ordinary prose. An earlier URL/code span
        # does not protect the rest of the sentence; its own bytes stay intact.
        if (short_reply and len(line) > 1 and spans[-1].rstrip().endswith('.')
                and not line.endswith('..') and not _ABBREVIATION.search(line)
                and not _STRUCTURED_LINE.match(line) and not _RESOURCE_END.search(line)):
            line = line[:-1].rstrip()
        lines.append(line)
    return '\n'.join(lines).strip()


def schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS owner_speech_observations (
        owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL, style TEXT NOT NULL, characters INTEGER NOT NULL,
        words INTEGER NOT NULL, lines INTEGER NOT NULL, starts_lower INTEGER NOT NULL,
        PRIMARY KEY(owner_id,connection_id,chat_id,message_id))''')


def observe(db, key, message_id, text, style):
    """Caller supplies an authenticated manual owner text event, never an AI reply."""
    identity = (key.owner_id, key.connection_id, key.chat_id)
    if type(message_id) is not int or message_id <= 0:
        return
    # An edit replaces the old measurements even when its replacement is ineligible.
    db.execute('DELETE FROM owner_speech_observations WHERE owner_id=? AND connection_id=? '
               'AND chat_id=? AND message_id=?', (*identity, message_id))
    if (not isinstance(text, str) or not 2 <= len(text) <= 2000
            or text.startswith('/') or '```' in text or not re.search(r'[А-Яа-яЁёA-Za-z]', text)):
        return
    letters = re.search(r'[А-Яа-яЁёA-Za-z]', text)
    db.execute('INSERT INTO owner_speech_observations VALUES(?,?,?,?,?,?,?,?,?)',
        (*identity, message_id, style, len(text), len(text.split()), len(text.splitlines()),
         int(letters.group().islower())))
    db.execute('''DELETE FROM owner_speech_observations WHERE owner_id=? AND connection_id=?
        AND chat_id=? AND message_id NOT IN (SELECT message_id FROM owner_speech_observations
        WHERE owner_id=? AND connection_id=? AND chat_id=? ORDER BY message_id DESC LIMIT 200)''',
        (*identity, *identity))


def categories(db, key):
    present = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    needed = {'contact_directory', 'contact_categories', 'contact_category_members'}
    if not needed <= present:
        return ()
    from contact_directory import ContactDirectory
    if not db.execute('PRAGMA query_only').fetchone()[0]:
        ContactDirectory._schema(db)
    return tuple((r[0], r[1]) for r in db.execute('''SELECT c.category_id,c.name
        FROM contact_directory d JOIN contact_category_members m
        ON m.owner_id=d.owner_id AND m.contact_id=d.contact_id JOIN contact_categories c
        ON c.owner_id=m.owner_id AND c.category_id=m.category_id
        LEFT JOIN contact_category_style s ON s.owner_id=c.owner_id AND s.category_id=c.category_id
        WHERE d.owner_id=? AND d.telegram_user_id=? ORDER BY COALESCE(s.priority,0) DESC,c.category_id''',
        (key.owner_id, key.chat_id)))


def category_style(db, key, audience):
    """First explicit ordinary rule wins; ordering is stable priority then ID."""
    for identifier, _ in audience:
        row = db.execute('SELECT style FROM contact_category_style WHERE owner_id=? AND category_id=?',
                         (key.owner_id, identifier)).fetchone()
        if row and row[0] in {'friendly','business','formal','organizer'}:
            return row[0], identifier
    return 'auto', ''


def measurements(db, key, style, audience):
    args = [key.owner_id, key.connection_id, key.chat_id]
    style_filter = '' if style == 'auto' else ' AND style=?'
    if style_filter:
        args.append(style)
    rows = db.execute('''SELECT characters,words,lines,starts_lower FROM owner_speech_observations
        WHERE owner_id=? AND connection_id=? AND chat_id=?''' + style_filter +
        ' ORDER BY message_id DESC LIMIT 200', args).fetchall()
    scope = 'dialogue'
    # Only anonymous numeric traits may cross dialogues within an owner/category.
    # No examples, names, private facts or permissions are transferred.
    if len(rows) < 5 and audience:
        ids = tuple(item[0] for item in audience)
        args = [key.owner_id, key.connection_id, *ids]
        if style_filter:
            args.append(style)
        rows = db.execute('''SELECT o.characters,o.words,o.lines,o.starts_lower
            FROM owner_speech_observations o WHERE o.owner_id=? AND o.connection_id=?
            AND EXISTS (SELECT 1 FROM contact_directory d JOIN contact_category_members m
            ON m.owner_id=d.owner_id AND m.contact_id=d.contact_id
            WHERE d.owner_id=o.owner_id AND d.telegram_user_id=o.chat_id
            AND m.category_id IN (''' + ','.join('?' for _ in ids) + '))' + style_filter +
            ' ORDER BY o.message_id DESC LIMIT 200', args).fetchall()
        scope = 'category'
    if len(rows) < 5:
        return {}
    return dict(source='manual_owner_events', scope=scope, samples=len(rows),
        typical_characters=int(statistics.median(r[0] for r in rows)),
        typical_words=int(statistics.median(r[1] for r in rows)),
        typical_lines=int(statistics.median(r[2] for r in rows)),
        lowercase_start_percent=round(100 * sum(r[3] for r in rows) / len(rows)))
