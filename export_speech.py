"""Match owner-authorized Desktop text to authenticated manual events. No external calls."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import statistics


STYLES = ('friendly', 'business', 'formal', 'organizer', 'flirt', 'troll')
VERSION = 1
_TABLE = 'export_speech_observations'
_METRICS = ('words', 'question', 'exclaim', 'bracket', 'multiline', 'conditional')
_HEX = re.compile('[0-9a-f]{64}')
_FORMAL = re.compile(r'\b(?:уважаем\w*|здравствуйте|прошу вас|благодарю вас|добрый (?:день|вечер)|с уважением)\b', re.I)
_ORGANIZE = re.compile(r'\b(?:ребята|коллеги|собираемся|голосуем|отпишитесь|распределим|передам преподавателю|все ли смогут)\b', re.I)
_BUSINESS = re.compile(r'\b(?:уточн\w*|услови\w*|дедлайн\w*|стоимость|во сколько|какое время|договори\w*|расписани\w*|по поводу)\b', re.I)
_SIGNATURE = re.compile(r'\b(?:ии|ai)[\s-]*(?:ассистент|помощник)|\b(?:секретарь|помощник) Виктора\b', re.I)
_CONDITIONAL = re.compile(r'\b(?:если|думаю|возможно|могу попробовать|постараюсь|скорее всего)\b', re.I)
# This vocabulary is fixed reviewed source code. Exported words, names and private
# examples can never enter the prompt even when they occur in many conversations.
_MOVES = tuple((instruction, re.compile(pattern, re.I)) for instruction, pattern in (
    ('Оговорить условие через «если…»', r'\bесли\b'),
    ('Предложить вариант через «можно…»', r'\bможно\b'),
    ('Для просьбы уместно «можешь…?»', r'\bможешь\b[^?]{0,140}\?'),
    ('Коротко подтвердить получение через «понял» или «хорошо»', r'^\s*(?:понял|хорошо)\b'),
    ('Обозначить предположение через «думаю…»', r'\bдумаю\b'),
    ('Подвести итог через «так что…»', r'\bтак что\b'),
    ('Уточнить время через «а когда…?» или «во сколько…?»', r'\b(?:а когда|во сколько)\b[^?]{0,100}\?'),
    ('В начале личного разговора допустимо «Привет!»', r'^\s*привет\b'),
    ('В начале официального разговора допустимо «Здравствуйте»', r'^\s*здравствуйте\b'),
    ('Предложить совместное действие через «давай…»', r'\bдава(?:й|йте)\b'),
))


def has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def inventory(db):
    owner = int(db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()[0])
    # Match the original authenticated manual event, not an account sender label.
    # Deletions/clear remove its observation. An AI ledger entry always supersedes it.
    rows = db.execute('''SELECT s.chat_id,s.message_id,s.content_hash,o.style,s.connection_id,d.control_revision
        FROM style_adaptation_sources s JOIN owner_speech_observations o
        USING(owner_id,connection_id,chat_id,message_id)
        JOIN dialog_memory d USING(owner_id,connection_id,chat_id)
        JOIN style_adaptation_state a USING(owner_id,connection_id,chat_id)
        WHERE s.owner_id=? AND NOT d.excluded AND a.enabled
        AND NOT EXISTS(SELECT 1 FROM conversation_ledger l WHERE l.owner_id=s.owner_id
            AND l.connection_id=s.connection_id AND l.chat_id=s.chat_id AND l.message_id=s.message_id)
        AND NOT EXISTS(SELECT 1 FROM messages m WHERE m.business_connection_id=s.connection_id
            AND m.chat_id=s.chat_id AND m.message_id=s.message_id AND (m.deleted OR m.sender_id!=s.owner_id))
        AND NOT EXISTS(SELECT 1 FROM style_adaptation_exclusions e WHERE e.owner_id=s.owner_id
            AND e.connection_id=s.connection_id AND e.chat_id=s.chat_id
            AND e.source_id='manual_owner_event:' || s.message_id)''', (owner,)).fetchall()
    privacy_rev = (db.execute('SELECT revision FROM privacy_policy WHERE owner_id=?',(owner,)).fetchone()
                   if has_table(db,'privacy_policy') else None)
    recipients = (dict(((connection,chat),rev) for connection,chat,rev in db.execute(
        'SELECT connection_id,chat_id,revision FROM privacy_recipients WHERE owner_id=?',(owner,)))
        if has_table(db,'privacy_recipients') else {})
    result = []
    for chat,mid,fp,style,connection,control in rows:
        fence = hashlib.sha256(json.dumps([owner,connection,chat,control,privacy_rev[0] if privacy_rev else 0,
                                           recipients.get((connection,chat),0)]).encode()).hexdigest()
        result.append((chat,mid,fp,style,fence,connection))
    return owner, result


def observed_text(m):
    text = m.get('text')
    entities = m.get('text_entities', [])
    if (not isinstance(text, str) or not 1 <= len(text) <= 2000
            or not isinstance(entities, list) or any(not isinstance(e, dict) or e.get('type') != 'plain' for e in entities)
            or any(key in m for key in ('via_bot','via_bot_id','sender_business_bot','business_bot','via_business_bot',
                       'forwarded_from','forwarded_from_id','saved_from','quote','media_type','file','photo','inline_bot_buttons'))
            or any('business_bot' in k for k in m) or text.startswith(('/', '>')) or '```' in text
            or '://' in text or _SIGNATURE.search(text) or not re.search('[А-Яа-яЁё]', text)):
        return None
    return text


def register_for(text, incoming, observed):
    # The auto profile records friendly as a default. Context may refine its ordinary register.
    # Special registers are never inferred from conversational vocabulary.
    if observed in STYLES and observed != 'friendly':
        return observed
    if _FORMAL.search(text): return 'formal'
    if _ORGANIZE.search(text) or _ORGANIZE.search(incoming): return 'organizer'
    if _BUSINESS.search(text) or _BUSINESS.search(incoming): return 'business'
    return 'friendly'


def features(text):
    moves = sum(1 << i for i, (_, pattern) in enumerate(_MOVES) if pattern.search(text))
    return [len(text.split()), int('?' in text), int('!' in text), int(bool(re.search(r'\)(?:\s|$)', text))),
            int('\n' in text), int(bool(_CONDITIONAL.search(text))), moves]


def measure(rows):
    """Only bounded numeric indicators leave the source dialogue."""
    return {'words': round(statistics.median(r[0] for r in rows)),
            **{name: round(100 * sum(r[i] for r in rows) / len(rows)) for i,name in enumerate(_METRICS[1:], 1)}}


def build(path, index):
    raw = path.read_bytes()
    payload = json.loads(raw)
    owner = index['owner']
    if type(owner) is not int or owner != payload.get('personal_information', {}).get('user_id'):
        raise ValueError('export_owner_mismatch')
    known = {}
    for chat, mid, fingerprint, style, fence in index['sources']:
        key = (chat, mid)
        known[key] = (fingerprint, style, fence) if key not in known else None
    raw_hash = hashlib.sha256(raw).hexdigest()
    del raw
    matched = {}
    direct = Counter()
    old_stats = defaultdict(list)
    # Conservative comparison corpus from before this secretary's September 2026
    # development. Account attribution alone is insufficient for runtime training.
    cutoff = int(datetime(2026,9,1,tzinfo=timezone.utc).timestamp())
    for chat in payload.get('chats', {}).get('list', []):
        if chat.get('type') != 'personal_chat' or chat.get('id') == owner:
            continue
        cid = chat['id']
        direct['chats'] += 1
        incoming, incoming_at = '', 0
        for message in chat.get('messages', []):
            direct['messages'] += 1
            if message.get('type') != 'message': continue
            txt = observed_text(message)
            stamp = int(message.get('date_unixtime', 0))
            if message.get('from_id') == 'user' + str(cid):
                incoming, incoming_at = (txt or '')[:500], stamp
                continue
            if message.get('from_id') != 'user' + str(owner): continue
            direct['account_outgoing'] += 1
            if not txt: continue
            mid = message.get('id')
            proof = known.get((cid, mid))
            context = incoming if 0 <= stamp-incoming_at <= 3600 else ''
            if 0 < stamp < cutoff:
                old_stats[register_for(txt, context, '')].append(features(txt))
            if not proof or hashlib.sha256(txt.encode()).hexdigest() != proof[0]: continue
            direct['matched_occurrences'] += 1
            matched[cid, mid] = [cid, mid, proof[0], proof[2], register_for(txt, context, proof[1]), *features(txt)]
    by_chat = sorted({cid for cid, _ in matched},
                     key=lambda c: hashlib.sha256(f'style-test-v1/{owner}/{c}'.encode()).digest())
    holdout_chats = set(by_chat[:max(1,len(by_chat)//5)]) if len(by_chat) >= 5 else set()
    by_style = [defaultdict(list), defaultdict(list)]
    samples = []
    for row in matched.values():
        held = row[0] in holdout_chats
        by_style[held][row[4]].append(row[5:])
        if not held: samples.append(row)
    report = {'archive': dict(direct), 'verified_manual': len(matched), 'training_chats': len(by_chat)-len(holdout_chats),
              'holdout_chats': len(holdout_chats), 'training_turns': len(samples),
              'holdout_turns': len(matched)-len(samples), 'registers': {}}
    for style in STYLES:
        report['registers'][style] = {
            label: {'turns': len(data), 'form': measure(data) if data else {}}
            for label, data in [('verified_train',by_style[0][style]), ('verified_holdout',by_style[1][style]),
                                ('pre_secretary_account_only',old_stats[style])]}
    return {'version': VERSION,'owner': owner,'archive_sha256': raw_hash,'samples': samples}, report


def schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS export_speech_observations(
        owner_id INTEGER NOT NULL,connection_id TEXT NOT NULL,chat_id INTEGER NOT NULL,message_id INTEGER NOT NULL,
        export_sha256 TEXT NOT NULL,source_hash TEXT NOT NULL,style TEXT NOT NULL,words INTEGER NOT NULL,
        question INTEGER NOT NULL,exclaim INTEGER NOT NULL,bracket INTEGER NOT NULL,multiline INTEGER NOT NULL,
        conditional INTEGER NOT NULL,moves INTEGER NOT NULL,
        PRIMARY KEY(owner_id,connection_id,chat_id,message_id))''')
    # Removal/edits of sources, revoked adaptation, or a privacy reset must survive re-enabling a switch.
    for table, event, condition in (
            ('owner_speech_observations','DELETE',' AND message_id=OLD.message_id'),
            ('style_adaptation_state','UPDATE OF enabled',' AND NEW.enabled=0'),
            ('dialog_memory','UPDATE OF excluded',' AND NEW.excluded=1'),
            ('dialog_memory','DELETE',''),
            ('privacy_recipients','UPDATE OF history_after_sequence',' AND NEW.history_after_sequence!=OLD.history_after_sequence')):
        if has_table(db, table):
            name = f'export_style_{table}_{event.split()[0]}'
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON {table}
                BEGIN DELETE FROM export_speech_observations WHERE owner_id=OLD.owner_id
                AND connection_id=OLD.connection_id AND chat_id=OLD.chat_id{condition}; END''')
    if has_table(db,'privacy_policy'):
        db.execute('''CREATE TRIGGER IF NOT EXISTS export_style_privacy_reset AFTER UPDATE OF revision ON privacy_policy
            WHEN NEW.revision!=OLD.revision BEGIN
            DELETE FROM export_speech_observations WHERE owner_id=NEW.owner_id; END''')


def install(db, package):
    owner, sources = inventory(db)
    if (set(package) != {'owner','version','archive_sha256','samples'} or type(package['owner']) is not int
            or owner != package['owner'] or package['version'] != VERSION
            or not _HEX.fullmatch(package['archive_sha256']) or not isinstance(package['samples'],list)
            or len(package['samples']) > 20_000):
        raise ValueError('export_style_invalid')
    joined = defaultdict(list)
    for cid, mid, fingerprint, _, fence, connection in sources:
        joined[cid,mid,fingerprint,fence].append(connection)
    verified = []
    for row in package['samples']:
        if (not isinstance(row, list) or len(row) != 12 or any(type(v) is not int or v <= 0 for v in row[:2])
                or not all(isinstance(v,str) and _HEX.fullmatch(v) for v in row[2:4]) or row[4] not in STYLES
                or type(row[5]) is not int or not 1<=row[5]<=2000
                or any(type(v) is not int or v not in (0,1) for v in row[6:-1])
                or type(row[-1]) is not int or not 0 <= row[-1] < (1 << len(_MOVES))):
            raise ValueError('export_style_row_invalid')
        cid,mid,fp,fence,style,*nums = row
        conns=joined.get((cid,mid,fp,fence), ())
        if len(conns) == 1:
            verified.append((owner,conns[0],cid,mid,package['archive_sha256'],fp,style,*nums))
    if not verified:
        raise ValueError('no_current_authenticated_manual_sources')
    schema(db)
    db.execute('DELETE FROM export_speech_observations WHERE owner_id=?',(owner,))
    db.executemany('INSERT INTO export_speech_observations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)', verified)
    return len(verified)


def profile(db, key, style):
    if not has_table(db, _TABLE):
        return {}
    off = db.execute('SELECT enabled FROM style_adaptation_state WHERE owner_id=? AND connection_id=? AND chat_id=?',
                     (key.owner_id,key.connection_id,key.chat_id)).fetchone()
    if off and not off[0]: return {}
    allowed = STYLES[:4] if style=='auto' else (style,)
    rows = db.execute('''SELECT e.chat_id,e.style,e.words,e.question,e.exclaim,e.bracket,e.multiline,e.conditional,e.moves
        FROM export_speech_observations e JOIN style_adaptation_sources s
        USING(owner_id,connection_id,chat_id,message_id)
        WHERE e.owner_id=? AND e.connection_id=? AND e.source_hash=s.content_hash
        AND NOT EXISTS(SELECT 1 FROM conversation_ledger l WHERE l.owner_id=e.owner_id AND
        l.connection_id=e.connection_id AND l.chat_id=e.chat_id AND l.message_id=e.message_id)''',
        (key.owner_id,key.connection_id))
    groups = defaultdict(list)
    for cid, register, *metrics, moves in rows:
        if register in allowed:
            groups[register].append((cid, metrics, moves))
    result = {}
    for register, group in groups.items():
        local = [row for row in group if row[0] == key.chat_id]
        if len(local) >= 20:
            sample, scope, min_chats = local, 'dialogue', 1
        elif len(group) >= 20 and len({row[0] for row in group}) >= 3:
            sample, scope, min_chats = group, 'shared', 3
        else:
            continue
        stats = measure([metrics for _, metrics, _ in sample])
        words = sorted(metrics[0] for _, metrics, _ in sample)
        stats.update(scope=scope, words_p90=words[(9 * len(words) - 1) // 10])
        ranked = []
        for index, (instruction, _) in enumerate(_MOVES):
            sources = [cid for cid, _, moves in sample if moves & (1 << index)]
            if len(sources) >= 4 and len(set(sources)) >= min_chats:
                ranked.append((-len(sources), index, instruction))
        if ranked:
            stats['forms'] = [instruction for _, _, instruction in sorted(ranked)[:5]]
        result[register] = stats
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    modes=parser.add_subparsers(dest='mode',required=True)
    modes.add_parser('inventory')
    build_mode=modes.add_parser('build')
    for field in ('export','index','output','report'):
        build_mode.add_argument('--'+field,type=Path,required=True)
    modes.add_parser('install')
    modes.add_parser('clear')
    args=parser.parse_args()
    if args.mode=='build':
        package, report=build(args.export,json.loads(args.index.read_text(encoding='utf-8-sig')))
        args.output.write_text(json.dumps(package,separators=(',',':')),encoding='utf-8')
        args.report.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        return
    from storage import DB_PATH
    if args.mode=='inventory':
        with sqlite3.connect(Path(DB_PATH).resolve().as_uri()+'?mode=ro',uri=True) as db:
            owner,rows=inventory(db)
            print(json.dumps({'owner':owner,'sources':[list(r[:5]) for r in rows]},separators=(',',':')))
    elif args.mode=='clear':
        with sqlite3.connect(DB_PATH,timeout=10) as db:
            if has_table(db,_TABLE):
                db.execute('DELETE FROM export_speech_observations WHERE owner_id=(SELECT value FROM settings WHERE key=?)',
                           ('owner_user_id',))
    else:
        import sys
        with sqlite3.connect(DB_PATH,timeout=10) as db:
            db.execute('BEGIN IMMEDIATE')
            count=install(db,json.load(sys.stdin))
        print('Verified manual training turns installed:', count)


if __name__=='__main__':
    main()
