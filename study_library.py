"""Read-only search of the owner-selected, published Google Drive study library."""

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from academic_retrieval import stem

PUBLISHED_FOLDER = "1VfgNLaj_Qkf03SQcFCi-KOTHUL1NGkhK"
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{6,160}\Z")
MIMES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/plain",
}
SOURCE_TERMS = re.compile(
    r"библиотек|с[оэ]ор|эор|пособи|учебник|методич|методическ|конспект|по материалам", re.IGNORECASE
)
FILE_REQUEST = re.compile(
    r"\b(?:пришл\w*|прислать|отправ\w*|скин\w*|скача\w*|подел\w*|найди|поищи|отыщи|подбери|покажи|нуж(?:ен|на|ны)|есть ли)\b",
    re.IGNORECASE,
)
QUESTION = re.compile(
    r"\b(?:объясни\w*|что такое|что означает|как (?:устроен\w*|работает)|"
    r"чем отлича\w*|в ч[её]м разниц\w*|из чего состоит|каков[аы]? (?:функц\w*|роль)|"
    r"(?:какие|сколько) (?:стади\w*|фаз\w*|этап\w*|фактор\w*|вид\w*|форм\w*|механизм\w*)|опиши\w*)\b",
    re.IGNORECASE,
)
BLOCKED = re.compile(
    r"://|@[\w.]+|\b(?:реши\w*|выполни\w*|сделай за меня|ключи к тест|готов\w+ ответ|"
    r"расписани\w*|пересдач\w*|преподавател\w*|старостат\w*|"
    r"правов\w*|положени\w*|договор\w*|приказ\w*|закон\w*|"
    r"паспорт\w*|парол\w*|мо[ийя]\s+(?:симптом|диагноз)|у меня болит)\b",
    re.IGNORECASE,
)
_STOP = set(
    "а и в на по об о у во из это что как чем для с за мне нас найти файл файла файлы "
    "фото ссылку ссылки материал материалы материалам материалу пожалуйста библиотеки "
    "библиотеке библиотека объясни объясните подскажи расскажи такое такая такой такие "
    "отправь отправьте пришли пришлите скинь пришлешь дай можешь учебной учебная учебник "
    "книга книгу учебника пособие пособия пособию методичку методичка лекцию лекции лекция "
    "конспект конспекты нужен нужна нужны есть ли про покажи найди подбери отыщи поищи вопрос чем отличаются "
    "курса курс курсе pdf docx txt мне просто загрузи расскажите каких зачем учебные работы "
    "сколько какой какая какие какое каков каковы которых котором почему чего где когда "
    "состоит между разница различие сколько каким чем называют называется является".split()
)
_GENERIC = {
    stem(s)
    for s in _STOP.union(
        {
            "говорится",
            "написано",
            "означает",
            "устроен",
            "функция",
            "работает",
            "объясняется",
            "отличается",
            "какова",
            "pdf",
            "xlsx",
            "pptx",
            "docx",
            "txt",
        }
    )
}
FILENAME = re.compile(r"[\w][\w ()«»,.'—–-]{1,245}\.(?:pdf|docx|txt|xlsx|pptx)", re.IGNORECASE)

_CREATE = re.compile(r"\b(?:сдела[йть]\w*|созда[йть]\w*|подготов\w*|сформиру\w*|собери|собрать|состав\w*|оформи\w*|сгенерир\w*)\b", re.I)
_GUIDE = re.compile(r"\b(?:pdf|пдф|конспект\w*|памятк\w*|учебн\w*\s+материал\w*)\b", re.I)
_SUBMISSION = re.compile(r"\b(?:реферат\w*|курсов\w*|домашн\w*\s+(?:работ\w*|задани\w*)|"
                         r"для сдачи|за меня|на оценку|ответ\w*\s+(?:на|к)\s+(?:контрольн\w*|тест\w*)|"
                         r"мои? ответ\w*|мою работ\w*|истори\w* болезн\w*|лечени\w* для меня)\b", re.I)
_GUIDE_FILLER = {stem(w) for w in ("пара пары паре занятию занятия подготовке подготовки подготовиться "
    "теме тема тему темам предмет предмету этому этой ней нему сегодняшней завтрашней краткий "
    "подробный удобный полную полный памятку пдф материал материалам формат формате виде "
    "план повторения файл пожалуйста студента студентов только своими словами можно можешь "
    "бро привет пожалуйста повторить мне нам учебные учебный подготовительный уроку парам "
    "вышли вместе и как-нибудь ты можешь ли можешь мне этой этому прошлой").split()}

GUIDE_TOPIC_QUESTION = "Для какой пары и по какой теме собрать PDF?"

def guide_subject(text):
    return (isinstance(text, str) and 2 <= len(text) <= 150 and 1 <= len(text.split()) <= 12
            and re.fullmatch(r"[\w «»(),-]+", text) is not None
            and not (BLOCKED.search(text) or _SUBMISSION.search(text) or _CREATE.search(text)
                     or FILE_REQUEST.search(text) or re.search(r"\b(?:позвон\w*|напиш\w*|оплат\w*|"
                         r"перевед\w*|удали\w*|подтверд\w*|закаж\w*|кому|моей почт\w*|ещ[её]|также)\b", text, re.I)))


def guide_followup(text, recent):
    """Use the last requested subject or the server's own clarification in this dialog."""
    kind, words = topic(text)
    if BLOCKED.search(text) or _SUBMISSION.search(text) or not recent:
        return kind, words, text
    if kind == "guide" and not words:
        peer = next((entry.text for entry in reversed(recent) if entry.role in {"human", "owner"}), "")
        prior_kind, prior_words = topic(peer)
        if prior_kind in {"answer", "file"} and prior_words:
            return kind, prior_words, text + "\nТема из предшествующего вопроса: " + peer
    if not kind and recent[-1].role == "assistant" and recent[-1].text == GUIDE_TOPIC_QUESTION and guide_subject(text):
        request = "Собери PDF по теме " + text
        return (*topic(request), request)
    return kind, words, text


def topic(text):
    if not isinstance(text, str) or not 3 <= len(text) <= 420 or "\n" in text or BLOCKED.search(text):
        return "", ()
    guide = bool(_CREATE.search(text) and _GUIDE.search(text))
    if guide and _SUBMISSION.search(text):
        return "", ()
    is_file = bool(
        FILENAME.fullmatch(text.strip())
        or (
            FILE_REQUEST.search(text)
            and (
                SOURCE_TERMS.search(text)
                or re.search(
                    r"\b(?:файл|книг\w*|презентаци\w*|лекци\w*|материал\w*|pdf|docx)\b",
                    text,
                    re.IGNORECASE,
                )
            )
        )
    )
    if not guide and not is_file and not SOURCE_TERMS.search(text) and not QUESTION.search(text):
        return "", ()
    if guide:
        text = _CREATE.sub(" ", text)
    words = [stem(s) for s in re.findall(r"[а-яёa-z0-9]{2,48}", text.casefold()) if s not in _STOP]
    words = tuple(dict.fromkeys(w for w in words if len(w) > 2 and w not in _GENERIC))
    if guide:
        return "guide", tuple(w for w in words if w not in _GUIDE_FILLER)[:12]
    if not words or len(words) > 12:
        return "", ()
    return ("file" if is_file else "answer"), words


@dataclass(frozen=True)
class Hit:
    id: str
    name: str
    mime: str
    size: int
    version: str
    checksum: str
    ancestors: tuple
    excerpt: str
    path: str

    @property
    def link(self):
        return "https://drive.google.com/file/d/" + self.id + "/view"


def lookup(index, root, words, kind):
    if root != PUBLISHED_FOLDER or not words or kind not in {"file", "answer", "guide"}:
        return ()
    path = Path(index)
    if not path.is_absolute() or not path.is_file():
        return ()
    expression = " AND ".join('"' + w + '"*' for w in words)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        if db.execute("SELECT folder FROM metadata").fetchone()[0] != root:
            return ()
        table = "titles" if kind == "file" else "passages"

        def ranked(table):
            return db.execute(
                f"""SELECT f.*,t.rowid AS passage FROM {table} t JOIN files f ON f.id=t.file
                      WHERE {table} MATCH ? ORDER BY bm25({table}),f.id LIMIT 60""",
                (expression,),
            ).fetchall()

        rows = ranked(table)
        if not rows:
            table = "passages" if kind == "file" else "titles"
            rows = ranked(table)
        related = {}
        if kind == "guide" and table == "passages":
            for row in rows:
                chunk_ids = related.setdefault(row["id"], [])
                if len(chunk_ids) < 3:
                    chunk_ids.append(row["passage"])
        result = []
        seen = set()
        for row in rows:
            identity = row["checksum"] or row["id"]
            if identity in seen:
                continue
            excerpt = ""
            if table == "passages":
                chunks = related.get(row["id"], [row["passage"]])
                excerpt = "\n\n".join(db.execute(
                    "SELECT body FROM passages WHERE rowid=?", (chunk,)
                ).fetchone()[0] for chunk in sorted(chunks))
                if not excerpt.strip():
                    continue
            seen.add(identity)
            result.append(
                Hit(
                    row["id"],
                    row["name"],
                    row["mime"],
                    row["size"],
                    row["version"],
                    row["checksum"],
                    tuple(json.loads(row["ancestors"])),
                    excerpt,
                    row["path"],
                )
            )
            if len(result) >= 3:
                break
        return tuple(result)


def select_named(hits, text):
    request = " ".join(re.findall(r"[\w]+", text.casefold()))
    matches = []
    for hit in hits:
        title = " ".join(re.findall(r"[\w]+", Path(hit.name).stem.casefold()))
        if title and " " + title + " " in " " + request + " ":
            matches.append((len(title), hit))
    if matches:
        length = max(n for n, _ in matches)
        return tuple(hit for n, hit in matches if n == length)
    return hits
