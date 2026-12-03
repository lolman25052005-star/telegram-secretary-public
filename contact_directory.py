"""Owner-only contact metadata and organization.

Categories alone never grant disclosure. Academic access requires a separate,
explicit source/category permission stored by the academic subsystem.

Imported names are private address-book labels, not names for prompts or replies.
Only the private Telegram picker may call accept_telegram_selection. Nothing in
this module creates a Business dialogue, reads message bodies, or sends messages.
"""
from contextlib import closing
import re
import sqlite3
import unicodedata
import uuid

import storage

MAX_CONTACTS = 5000
MAX_CATEGORIES = 100
MAX_BULK = 100
DEFAULT_CATEGORIES = ('Мои студенты', 'Студенты других групп', 'Личные контакты')
IMPORT_SOURCES = frozenset(('telegram_export', 'chat_profile', 'telegram_contacts'))


class ContactDirectoryError(ValueError):
    """Fixed content-free diagnostics; no names, phones, SQL or stored values."""


def _require(condition, code='contact_invalid'):
    if not condition:
        raise ContactDirectoryError(code)


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _identifier(value):
    _require(isinstance(value, str) and re.fullmatch('[a-f0-9]{32}', value) is not None)
    return value


def _text(value, maximum, *, empty=False):
    _require(isinstance(value, str) and len(value) <= maximum
        and all(unicodedata.category(c) not in {'Cc', 'Cf', 'Cs'} for c in value))
    value = ' '.join(unicodedata.normalize('NFC', value).split())
    _require(bool(value) or empty)
    return value


def _username(value):
    if value is None or value == '':
        return None
    _require(isinstance(value, str))
    value = value.removeprefix('@')
    _require(re.fullmatch('[A-Za-z0-9_]{1,32}', value) is not None)
    return value


def _display_name(value, *, fallback='Собеседник'):
    """Untrusted UI label only: a strange Telegram name cannot hide the book."""
    if not isinstance(value,str):return fallback
    cleaned=''.join(' ' if c.isspace() else c for c in value[:2000]
        if c.isspace() or unicodedata.category(c) not in {'Cc','Cf','Cs'})
    return (' '.join(unicodedata.normalize('NFC',cleaned).split())[:200] or fallback)


def _external_username(value):
    try:return _username(value)
    except ContactDirectoryError:return None


def _phone(value):
    if value is None or value == '':
        return None
    value = _text(value, 40)
    _require(re.fullmatch(r'[+0-9 ()-]{3,40}', value) is not None)
    return value


def _full_phone(value):
    """Exact full digits only; never suffixes, local-number guessing or names."""
    if not isinstance(value,str):return None
    value=re.sub(r'[ ()-]','',value)
    if re.fullmatch(r'\+?[1-9][0-9]{7,14}',value) is None:return None
    return value.removeprefix('+')


class ContactDirectory:
    def __init__(self, connect=None):
        self.connect = connect or (lambda: sqlite3.connect(storage.DB_PATH, timeout=2))

    def academic_membership(self, owner, chat_id, category_ids):
        _require(_positive(chat_id) and isinstance(category_ids,(tuple,list)) and len(category_ids)<=MAX_CATEGORIES)
        for value in category_ids:
            _identifier(value)
        def read(db):
            ids=tuple(r[0] for r in db.execute('''SELECT m.category_id FROM contact_category_members m
                JOIN contact_categories c ON c.owner_id=m.owner_id AND c.category_id=m.category_id
                JOIN contact_directory d ON d.owner_id=m.owner_id AND d.contact_id=m.contact_id
                WHERE d.owner_id=? AND d.telegram_user_id=? ORDER BY m.category_id''',(owner,chat_id))
                if r[0] in category_ids)
            return self._revision(db,owner),ids
        return self._read(owner,read,missing=(0,()))

    @staticmethod
    def _authorize(db, owner):
        row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        _require(_positive(owner) and row is not None and row[0] == str(owner), 'contact_owner_denied')

    @staticmethod
    def _schema(db):
        db.execute('''CREATE TABLE IF NOT EXISTS contact_directory_policy (
            owner_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0)''')
        db.execute('''CREATE TABLE IF NOT EXISTS contact_directory (
            owner_id INTEGER NOT NULL, contact_id TEXT NOT NULL,
            telegram_user_id INTEGER, name TEXT NOT NULL, name_fold TEXT NOT NULL,
            username TEXT, username_fold TEXT, phone TEXT,
            priority INTEGER NOT NULL DEFAULT 0, telegram_selected INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(owner_id,contact_id), UNIQUE(owner_id,telegram_user_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS contact_directory_sources (
            owner_id INTEGER NOT NULL, source TEXT NOT NULL, source_key TEXT NOT NULL,
            contact_id TEXT NOT NULL, name TEXT NOT NULL, name_fold TEXT NOT NULL, phone TEXT,
            PRIMARY KEY(owner_id,source,source_key))''')
        db.execute('''CREATE TABLE IF NOT EXISTS contact_categories (
            owner_id INTEGER NOT NULL, category_id TEXT NOT NULL,
            name TEXT NOT NULL, name_fold TEXT NOT NULL,
            PRIMARY KEY(owner_id,category_id), UNIQUE(owner_id,name_fold))''')
        db.execute('''CREATE TABLE IF NOT EXISTS contact_category_members (
            owner_id INTEGER NOT NULL, category_id TEXT NOT NULL, contact_id TEXT NOT NULL,
            PRIMARY KEY(owner_id,category_id,contact_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS contact_confirmed_names (
            owner_id INTEGER NOT NULL, contact_id TEXT NOT NULL, name TEXT NOT NULL, name_fold TEXT NOT NULL,
            PRIMARY KEY(owner_id,contact_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS contact_merge_conflicts (
            owner_id INTEGER NOT NULL,contact_id TEXT NOT NULL,other_id TEXT NOT NULL,
            reason TEXT NOT NULL,PRIMARY KEY(owner_id,contact_id,other_id))''')
        # Private address-book metadata; never add these fields to AI context.
        db.execute('''CREATE TABLE IF NOT EXISTS contact_book_review (
            owner_id INTEGER NOT NULL, contact_id TEXT NOT NULL, hidden INTEGER NOT NULL,
            private_name TEXT NOT NULL, name_fold TEXT NOT NULL, role TEXT NOT NULL,
            relationship TEXT NOT NULL, merged_into TEXT,
            PRIMARY KEY(owner_id,contact_id))''')
        # Sidecar keeps old category rows readable by the previous release.
        db.execute('''CREATE TABLE IF NOT EXISTS contact_category_style (
            owner_id INTEGER NOT NULL, category_id TEXT NOT NULL,
            style TEXT NOT NULL, priority INTEGER NOT NULL,
            PRIMARY KEY(owner_id,category_id))''')
        # Freeze the historical defaults to stable IDs once. A later rename is
        # presentation only and must never silently change a person's manner.
        db.execute('''INSERT OR IGNORE INTO contact_category_style
            SELECT owner_id,category_id,
                CASE WHEN name IN ('Мои студенты','Студенты других групп') THEN 'business' ELSE 'auto' END,
                CASE name WHEN 'Мои студенты' THEN 100 WHEN 'Студенты других групп' THEN 90
                    WHEN 'Личные контакты' THEN 80 ELSE 0 END FROM contact_categories''')

    @classmethod
    def _defaults(cls, db, owner):
        row = db.execute('SELECT 1 FROM contact_directory_policy WHERE owner_id=?', (owner,)).fetchone()
        if row is None:
            db.execute('INSERT INTO contact_directory_policy VALUES(?,0)', (owner,))
            db.executemany('INSERT INTO contact_categories VALUES(?,?,?,?)',
                ((owner, uuid.uuid4().hex, name, name.casefold()) for name in DEFAULT_CATEGORIES))
            cls._schema(db)

    @staticmethod
    def _invalidate_styles(db, owner):
        """Category control changes invalidate replies in the same transaction.

        This conservative owner-wide fence also covers merge/deleted membership
        races; it changes no fact grants or conversational permissions.
        """
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'personalization_policy' in tables:
            db.execute('UPDATE personalization_policy SET revision=revision+1 WHERE owner_id=?', (owner,))
        if 'personalization_drafts' in tables:
            db.execute("UPDATE personalization_drafts SET state='cancelled',version=version+1 "
                "WHERE owner_id=? AND state IN ('prepared','ready')", (owner,))

    @staticmethod
    def _revision(db, owner):
        return db.execute('SELECT revision FROM contact_directory_policy WHERE owner_id=?', (owner,)).fetchone()[0]

    @staticmethod
    def _bump(db, owner):
        db.execute('UPDATE contact_directory_policy SET revision=revision+1 WHERE owner_id=?', (owner,))

    @classmethod
    def _expect(cls, db, owner, revision):
        _require(type(revision) is int and revision >= 0)
        _require(cls._revision(db, owner) == revision, 'contact_stale')

    @staticmethod
    def _exists(db, table):
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None

    @classmethod
    def _card(cls, db, owner, identifier):
        _identifier(identifier)
        row = db.execute('SELECT * FROM contact_directory WHERE owner_id=? AND contact_id=?', (owner, identifier)).fetchone()
        _require(row is not None, 'contact_unknown')
        return row

    @classmethod
    def _upsert(cls, db, owner, *, source, source_key, name, username=None, phone=None,
                telegram_user_id=None, priority=0, selected=False):
        _text(source_key, 512)
        _require(telegram_user_id is None or (_positive(telegram_user_id) and telegram_user_id != owner))
        name, username, phone = _display_name(name), _external_username(username), _phone(phone)
        mapped = db.execute('''SELECT c.* FROM contact_directory_sources s JOIN contact_directory c
            ON c.owner_id=s.owner_id AND c.contact_id=s.contact_id
            WHERE s.owner_id=? AND s.source=? AND s.source_key=?''', (owner, source, source_key)).fetchone()
        existing = (db.execute('SELECT * FROM contact_directory WHERE owner_id=? AND telegram_user_id=?',
            (owner, telegram_user_id)).fetchone() if telegram_user_id is not None else None)
        if mapped is not None:
            _require(telegram_user_id is None or mapped['telegram_user_id'] == telegram_user_id, 'contact_identity_conflict')
            _require(existing is None or existing['contact_id'] == mapped['contact_id'], 'contact_identity_conflict')
        row = mapped if mapped is not None else existing
        changed = False
        if row is None:
            _require(db.execute('SELECT count(*) FROM contact_directory WHERE owner_id=?', (owner,)).fetchone()[0]
                < MAX_CONTACTS, 'contact_limit')
            identifier = uuid.uuid4().hex
            db.execute('INSERT INTO contact_directory VALUES(?,?,?,?,?,?,?,?,?,?)',
                (owner, identifier, telegram_user_id, name, name.casefold(), username,
                 username.casefold() if username else None, phone, priority, int(selected)))
            changed = True
        else:
            identifier = row['contact_id']
            replace = priority >= row['priority']
            # A selected Telegram card is a fresh owner-mediated observation.
            # Legacy dialog metadata may be older; only another selection may
            # refresh this tag until timestamped live observations are added.
            refresh_username = replace
            values = (name if replace else row['name'], name.casefold() if replace else row['name_fold'],
                username if refresh_username else row['username'],
                (username.casefold() if username else None) if refresh_username else row['username_fold'],
                phone or row['phone'], max(priority, row['priority']), int(selected or row['telegram_selected']))
            before = tuple(row[k] for k in ('name','name_fold','username','username_fold','phone','priority','telegram_selected'))
            if values != before:
                db.execute('''UPDATE contact_directory SET name=?,name_fold=?,username=?,username_fold=?,
                    phone=?,priority=?,telegram_selected=? WHERE owner_id=? AND contact_id=?''', (*values, owner, identifier))
                changed = True
        inserted = db.execute('INSERT OR IGNORE INTO contact_directory_sources VALUES(?,?,?,?,?,?,?)',
            (owner, source, source_key, identifier, name, name.casefold(), phone)).rowcount
        return identifier, changed or bool(inserted)

    @classmethod
    def _sync_live(cls, db, owner):
        if not cls._exists(db, 'dialog_memory'):
            return False
        rows = db.execute('''SELECT connection_id,chat_id,label,username FROM dialog_memory
            WHERE owner_id=? AND chat_id>0 AND chat_id!=? ORDER BY connection_id,chat_id LIMIT ?''',
            (owner, owner, MAX_CONTACTS + 1)).fetchall()
        rows=rows[:MAX_CONTACTS]
        changed = False
        known={r[0] for r in db.execute('SELECT telegram_user_id FROM contact_directory WHERE owner_id=?',(owner,))}
        count=db.execute('SELECT count(*) FROM contact_directory WHERE owner_id=?',(owner,)).fetchone()[0]
        for row in rows:
            if row['chat_id'] not in known:
                if count>=MAX_CONTACTS:continue
                known.add(row['chat_id']);count+=1
            _, updated = cls._upsert(db, owner, source='business_dialog',
                source_key=f"{row['connection_id']}:{row['chat_id']}",
                name=(row['label'] or 'Собеседник')[:200], username=row['username'],
                telegram_user_id=row['chat_id'], priority=2)
            changed |= updated
        return changed

    def _run(self, owner, action, *, sync=False):
        try:
            with closing(self.connect()) as db:
                db.row_factory = sqlite3.Row
                db.execute('BEGIN IMMEDIATE')
                try:
                    self._authorize(db, owner); self._schema(db); self._defaults(db, owner)
                    if sync and self._sync_live(db, owner):
                        self._bump(db, owner)
                    result = action(db)
                    self._authorize(db, owner)
                    db.commit()
                    return result
                except BaseException:
                    db.rollback(); raise
        except ContactDirectoryError:
            raise
        except sqlite3.OperationalError as exc:
            if 'locked' in str(exc).lower():
                raise ContactDirectoryError('contact_busy') from None
            raise ContactDirectoryError('contact_unavailable') from None
        except Exception:
            raise ContactDirectoryError('contact_unavailable') from None

    def initialize(self, owner):
        """Trusted startup migration, never called by a GET projection."""
        return self._run(owner, lambda db: self._revision(db, owner), sync=True)

    def _read(self, owner, action, *, missing=None):
        try:
            with closing(self.connect()) as db:
                db.row_factory=sqlite3.Row
                db.execute('PRAGMA query_only=ON')
                db.execute('BEGIN')
                self._authorize(db,owner)
                if not self._exists(db,'contact_directory_policy'):
                    return missing
                return action(db)
        except ContactDirectoryError: raise
        except sqlite3.Error as exc:
            raise ContactDirectoryError('contact_busy' if 'locked' in str(exc).lower() else 'contact_unavailable') from None

    @classmethod
    def observe_dialog(cls, db, owner, connection, chat_id, label, username):
        """Trusted ingress metadata in the caller's write transaction, not controls."""
        cls._authorize(db,owner);cls._schema(db);cls._defaults(db,owner)
        previous=db.row_factory;db.row_factory=sqlite3.Row
        try:
            if (db.execute('SELECT count(*) FROM contact_directory WHERE owner_id=?',(owner,)).fetchone()[0]>=MAX_CONTACTS
                    and db.execute('SELECT 1 FROM contact_directory WHERE owner_id=? AND telegram_user_id=?',(owner,chat_id)).fetchone() is None):
                return  # Optional UI metadata must not block verified message ingestion.
            cls._upsert(db,owner,source='business_dialog',source_key=f'{connection}:{chat_id}',
                name=label or 'Собеседник',username=username,telegram_user_id=chat_id,priority=2)
        finally: db.row_factory=previous

    @classmethod
    def confirmed_name(cls, db, owner, chat_id):
        if not cls._exists(db,'contact_confirmed_names'):return ''
        row=db.execute("""SELECT n.name FROM contact_confirmed_names n JOIN contact_directory c
            ON c.owner_id=n.owner_id AND c.contact_id=n.contact_id
            WHERE c.owner_id=? AND c.telegram_user_id=?""",(owner,chat_id)).fetchone()
        return row[0] if row else ''

    def set_name(self, owner, contact_id, name, *, expected_revision):
        _identifier(contact_id);name=_text(name,80,empty=True)
        def change(db):
            self._expect(db,owner,expected_revision);card=self._card(db,owner,contact_id)
            previous=db.execute('SELECT name FROM contact_confirmed_names WHERE owner_id=? AND contact_id=?',(owner,contact_id)).fetchone()
            if name==(previous[0] if previous else ''):return self._revision(db,owner)
            db.execute('DELETE FROM contact_confirmed_names WHERE owner_id=? AND contact_id=?',(owner,contact_id))
            if name:db.execute('INSERT INTO contact_confirmed_names VALUES(?,?,?,?)',(owner,contact_id,name,name.casefold()))
            chat=card['telegram_user_id']
            if chat is not None:
                if self._exists(db,'dialog_memory'):
                    columns={row[1] for row in db.execute('PRAGMA table_info(dialog_memory)')}
                    if {'revision','control_revision'}<=columns:
                        db.execute('UPDATE dialog_memory SET revision=revision+1,control_revision=control_revision+1 WHERE owner_id=? AND chat_id=?',(owner,chat))
                if self._exists(db,'personalization_policy'):
                    db.execute('UPDATE personalization_policy SET revision=revision+1,context_epoch=context_epoch+1 WHERE owner_id=? AND chat_id=?',(owner,chat))
                if self._exists(db,'personalization_drafts'):
                    db.execute("UPDATE personalization_drafts SET state='cancelled',version=version+1 WHERE owner_id=? AND chat_id=? AND state IN ('prepared','ready')",(owner,chat))
            self._bump(db,owner);return self._revision(db,owner)
        return self._run(owner,change)

    def import_contacts(self, owner, records, *, source='telegram_export'):
        _require(isinstance(source,str) and source in IMPORT_SOURCES
            and isinstance(records, (list, tuple)) and len(records) <= MAX_CONTACTS)
        prepared, seen = [], set()
        for record in records:
            _require(type(record) is dict and {'source_key','name'} <= set(record)
                and set(record) <= {'source_key','name','username','phone','telegram_user_id'})
            key = _text(record['source_key'], 512)
            _require(key not in seen, 'contact_duplicate_source'); seen.add(key)
            prepared.append(dict(record))
        def change(db):
            ids, changed = [], False
            for record in prepared:
                if source == 'telegram_contacts':
                    _require(_positive(record.get('telegram_user_id'))
                        and record['source_key'] == str(record['telegram_user_id']), 'contact_identity_conflict')
                identifier, updated = self._upsert(db, owner, source=source,
                    priority=3 if source == 'telegram_contacts' else int(source == 'chat_profile'), **record)
                ids.append(identifier); changed |= updated
            if changed: self._bump(db, owner)
            return {'contact_ids': ids, 'changed': changed, 'revision': self._revision(db, owner)}
        return self._run(owner, change)

    def import_export(self, owner, records, *, source_id):
        """Trusted metadata-only import; source_id is the immutable file SHA256."""
        _require(isinstance(source_id, str) and re.fullmatch('[a-f0-9]{64}', source_id) is not None)
        _require(isinstance(records, (list, tuple)) and len(records) <= MAX_CONTACTS)
        prepared = []
        for index, row in enumerate(records):
            _require(type(row) is dict and set(row) <= {'first_name','last_name','phone_number'})
            first = _display_name(row.get('first_name',''),fallback='')
            last = _display_name(row.get('last_name',''),fallback='')
            prepared.append({'source_key':f'{source_id}:{index}',
                'name':(' '.join(filter(None, (first, last))) or 'Без имени'),
                'phone':row.get('phone_number')})
        return self.import_contacts(owner, prepared)

    @classmethod
    def _merge_unlinked(cls,db,owner,target_id,canonical):
        target=cls._card(db,owner,target_id)
        established=cls._card(db,owner,canonical)
        _require(not db.execute('SELECT 1 FROM contact_book_review WHERE owner_id=? AND hidden=1 AND contact_id IN (?,?)',
            (owner,target_id,canonical)).fetchone(),'contact_review_excluded')
        _require(target['telegram_user_id'] is None and _positive(established['telegram_user_id']),
            'contact_identity_conflict')
        names=db.execute('''SELECT name FROM contact_confirmed_names
            WHERE owner_id=? AND contact_id IN (?,?)''',(owner,canonical,target_id)).fetchall()
        _require(len({r['name'] for r in names})<=1,'contact_merge_conflict')
        db.execute('UPDATE contact_directory_sources SET contact_id=? WHERE owner_id=? AND contact_id=?',
            (canonical,owner,target_id))
        db.execute('''INSERT OR IGNORE INTO contact_category_members
            SELECT owner_id,category_id,? FROM contact_category_members WHERE owner_id=? AND contact_id=?''',
            (canonical,owner,target_id))
        db.execute('DELETE FROM contact_category_members WHERE owner_id=? AND contact_id=?',(owner,target_id))
        db.execute('''INSERT OR IGNORE INTO contact_confirmed_names SELECT owner_id,?,name,name_fold
            FROM contact_confirmed_names WHERE owner_id=? AND contact_id=?''',(canonical,owner,target_id))
        db.execute('DELETE FROM contact_confirmed_names WHERE owner_id=? AND contact_id=?',(owner,target_id))
        if target['phone']:
            db.execute('UPDATE contact_directory SET phone=COALESCE(phone,?) WHERE owner_id=? AND contact_id=?',
                (target['phone'],owner,canonical))
        db.execute('DELETE FROM contact_directory WHERE owner_id=? AND contact_id=?',(owner,target_id))
        db.execute('DELETE FROM contact_merge_conflicts WHERE owner_id=? AND (contact_id=? OR other_id=?)',
            (owner,target_id,target_id))

    def sync_telegram_contacts(self,owner,records,*,source_guard=None):
        """Trusted fresh account-contact metadata, with conservative phone bridge.

        A stable Telegram ID always wins. A unique exact full phone may link one
        unlinked address-book card, but can never move another bound Telegram
        identity. Categories/sources are unioned; conflicting explicit names
        remain separate and are reported. This does not select a bot recipient,
        create a dialogue or change individual grants/communication settings.
        """
        _require(isinstance(records,(list,tuple)) and len(records)<=MAX_CONTACTS)
        _require(source_guard is None or callable(source_guard))
        prepared=[]; ids=set(); snapshot_phones={}
        for row in records:
            _require(type(row) is dict and set(row)=={'telegram_user_id','name','username','phone'})
            uid=row['telegram_user_id']
            _require(_positive(uid) and uid!=owner and uid not in ids)
            ids.add(uid)
            item=dict(telegram_user_id=uid,name=_display_name(row['name']),
                username=_external_username(row['username']),phone=_phone(row['phone']))
            prepared.append(item)
            phone=_full_phone(item['phone'])
            if phone:snapshot_phones.setdefault(phone,set()).add(uid)
        def change(db):
            _require(source_guard is None or source_guard() is True,'contact_sync_stale')
            before_conflicts={tuple(r) for r in db.execute('SELECT contact_id,other_id,reason FROM contact_merge_conflicts WHERE owner_id=?',(owner,))}
            db.execute('DELETE FROM contact_merge_conflicts WHERE owner_id=?',(owner,))
            cards=list(db.execute('SELECT * FROM contact_directory WHERE owner_id=?',(owner,)))
            hidden={r[0] for r in db.execute('SELECT contact_id FROM contact_book_review WHERE owner_id=? AND hidden=1',(owner,))}
            phone_cards={}
            for card in cards:
                if card['contact_id'] in hidden:continue
                phone=_full_phone(card['phone'])
                if phone:phone_cards.setdefault(phone,[]).append(card)
            changed=linked=merged=updated=ambiguous=conflicts=limited=0
            for item in prepared:
                uid=item['telegram_user_id']; phone=_full_phone(item['phone'])
                bound=db.execute('SELECT * FROM contact_directory WHERE owner_id=? AND telegram_user_id=?',(owner,uid)).fetchone()
                if bound is not None and bound['contact_id'] in hidden:continue
                matches=phone_cards.get(phone,[]) if phone else []
                unlinked=[r for r in matches if r['telegram_user_id'] is None]
                conflict_ids=[r for r in matches if r['telegram_user_id'] not in (None,uid)]
                candidate=(unlinked[0] if len(unlinked)==1 and not conflict_ids
                    and len(snapshot_phones.get(phone,()))==1 else None)
                if unlinked and candidate is None:ambiguous+=1
                if bound is None and candidate is not None:
                    db.execute('UPDATE contact_directory SET telegram_user_id=? WHERE owner_id=? AND contact_id=?',
                        (uid,owner,candidate['contact_id']))
                    linked+=1; changed=1
                elif bound is not None and candidate is not None:
                    try:
                        self._merge_unlinked(db,owner,candidate['contact_id'],bound['contact_id'])
                        merged+=1; changed=1
                    except ContactDirectoryError as error:
                        if str(error)!='contact_merge_conflict':raise
                        db.execute('INSERT INTO contact_merge_conflicts VALUES(?,?,?,?)',
                            (owner,candidate['contact_id'],bound['contact_id'],'confirmed_name'))
                        conflicts+=1
                if bound is None and candidate is None and db.execute('SELECT count(*) FROM contact_directory WHERE owner_id=?',(owner,)).fetchone()[0]>=MAX_CONTACTS:
                    limited+=1;continue
                _,did_update=self._upsert(db,owner,source='telegram_contacts',source_key=str(uid),
                    priority=3,**item)
                updated+=int(did_update); changed|=int(did_update)
            after_conflicts={tuple(r) for r in db.execute('SELECT contact_id,other_id,reason FROM contact_merge_conflicts WHERE owner_id=?',(owner,))}
            if changed or before_conflicts!=after_conflicts:self._bump(db,owner)
            if linked or merged:self._invalidate_styles(db,owner)
            _require(source_guard is None or source_guard() is True,'contact_sync_stale')
            return dict(updated=updated,linked=linked,merged=merged,ambiguous=ambiguous,
                conflicts=conflicts,limited=limited,revision=self._revision(db,owner))
        return self._run(owner,change)

    @classmethod
    def accept_telegram_selection(cls, db, owner, users, *, target_contact_id=None):
        """Private authenticated owner picker ONLY; joins caller transaction.

        Caller verifies request_id, user_is_bot=False, expiry and one-time claim.
        The adapter grants no facts and never creates a connected conversation.
        """
        _require(db.in_transaction, 'contact_transaction_required')
        db.row_factory = sqlite3.Row
        cls._authorize(db, owner); cls._schema(db); cls._defaults(db, owner)
        _require(isinstance(users, (list, tuple)) and 1 <= len(users) <= 10)
        _require(target_contact_id is None or len(users) == 1)
        prepared, seen = [], set()
        for user in users:
            _require(type(user) is dict and {'user_id','first_name'} <= set(user)
                and set(user) <= {'user_id','first_name','last_name','username'})
            identifier = user['user_id']
            _require(_positive(identifier) and identifier != owner and identifier not in seen)
            seen.add(identifier)
            first = _display_name(user['first_name'],fallback='')
            last = _display_name(user.get('last_name') or '',fallback='')
            prepared.append({'telegram_user_id':identifier,
                'name':(' '.join(filter(None, (first,last))) or 'Пользователь Telegram'),
                'username':_external_username(user.get('username'))})
        merged = False
        if target_contact_id is not None:
            target = cls._card(db, owner, target_contact_id)
            user_id = prepared[0]['telegram_user_id']
            _require(target['telegram_user_id'] in (None, user_id), 'contact_identity_conflict')
            other = db.execute('SELECT contact_id FROM contact_directory WHERE owner_id=? AND telegram_user_id=?',
                (owner, user_id)).fetchone()
            if other is not None and other['contact_id'] != target_contact_id:
                # A targeted owner picker is the identity assertion. Keep the
                # already established stable-ID card and every existing grant.
                _require(target['telegram_user_id'] is None, 'contact_identity_conflict')
                canonical = other['contact_id']
                cls._merge_unlinked(db,owner,target_contact_id,canonical)
                merged = True
            else:
                db.execute('UPDATE contact_directory SET telegram_user_id=? WHERE owner_id=? AND contact_id=?',
                    (user_id, owner, target_contact_id))
        ids = []
        changed = target_contact_id is not None
        for user in prepared:
            identifier, updated = cls._upsert(db, owner, source='telegram_selection',
                source_key=str(user['telegram_user_id']), priority=3, selected=True, **user)
            ids.append(identifier); changed |= updated
        if changed:
            cls._bump(db, owner)
            if target_contact_id is not None:
                cls._invalidate_styles(db, owner)
        cls._authorize(db, owner)
        return {'contact_ids':tuple(ids), 'merged':merged}

    upsert_shared_users = accept_telegram_selection

    @classmethod
    def selected_in_connection(cls, db, owner, connection, chat_id):
        """Owner-write preauthorization only. Runtime snapshots still need a dialogue."""
        if not cls._exists(db, 'contact_directory') or not cls._exists(db, 'dialog_memory'):
            return False
        return (db.execute('''SELECT 1 FROM contact_directory WHERE owner_id=?
            AND telegram_user_id=? AND telegram_selected=1''', (owner, chat_id)).fetchone() is not None
            and db.execute('SELECT 1 FROM dialog_memory WHERE owner_id=? AND connection_id=? LIMIT 1',
                (owner, connection)).fetchone() is not None)

    @classmethod
    def _item(cls, db, owner, row, *, detail=False):
        connections = []
        if row['telegram_user_id'] is not None and cls._exists(db, 'dialog_memory'):
            connections = [r[0] for r in db.execute('''SELECT connection_id FROM dialog_memory
                WHERE owner_id=? AND chat_id=? ORDER BY connection_id''', (owner, row['telegram_user_id']))]
        item = {k:row[k] for k in ('contact_id','name','username','telegram_user_id')}
        confirmed=db.execute('SELECT name FROM contact_confirmed_names WHERE owner_id=? AND contact_id=?',(owner,row['contact_id'])).fetchone() if cls._exists(db,'contact_confirmed_names') else None
        item['confirmed_name']=confirmed[0] if confirmed else ''
        conflict=db.execute('''SELECT reason FROM contact_merge_conflicts WHERE owner_id=?
            AND (contact_id=? OR other_id=?) LIMIT 1''',(owner,row['contact_id'],row['contact_id'])).fetchone() if cls._exists(db,'contact_merge_conflicts') else None
        item['merge_conflict']=conflict[0] if conflict else ''
        item['private_label']=_display_name(item['name'])
        item['name']=item['confirmed_name'] or item['private_label']
        if cls._exists(db,'contact_book_review'):
            reviewed=db.execute('SELECT private_name,role,relationship,hidden FROM contact_book_review WHERE owner_id=? AND contact_id=?',
                (owner,row['contact_id'])).fetchone()
            if reviewed:
                if reviewed[0]:item['name']=item['private_label']=reviewed[0]
                item['private_role'],item['private_relationship']=reviewed[1],reviewed[2]
                item['book_excluded']=bool(reviewed[3])
        item['telegram_selected'] = bool(row['telegram_selected'])
        item['connection_ids'] = connections
        item['link_state'] = ('bound' if connections else 'selected' if row['telegram_selected'] else
            'identified' if row['telegram_user_id'] is not None else 'unlinked')
        item['category_ids'] = [r[0] for r in db.execute('''SELECT category_id FROM contact_category_members
            WHERE owner_id=? AND contact_id=? ORDER BY category_id''', (owner, row['contact_id']))]
        if detail: item['phone'] = row['phone']
        return item

    @staticmethod
    def _categories(db, owner):
        return [dict(row) for row in db.execute('''SELECT c.category_id,c.name,count(m.contact_id) AS count,
            COALESCE(s.style,'auto') AS style,COALESCE(s.priority,0) AS priority
            FROM contact_categories c LEFT JOIN contact_category_members m
            ON m.owner_id=c.owner_id AND m.category_id=c.category_id LEFT JOIN contact_category_style s
            ON s.owner_id=c.owner_id AND s.category_id=c.category_id WHERE c.owner_id=?
            GROUP BY c.category_id,c.name ORDER BY priority DESC,c.category_id''', (owner,))]

    def list_contacts(self, owner, *, query='', offset=0, limit=30, category_id=None, contact_id=None, uncategorized=False):
        query = _text(query, 100, empty=True).removeprefix('@').casefold()
        _require(type(offset) is int and 0 <= offset <= MAX_CONTACTS
            and type(limit) is int and 1 <= limit <= 100)
        if category_id is not None: _identifier(category_id)
        if contact_id is not None: _identifier(contact_id)
        _require(type(uncategorized) is bool and not (uncategorized and (category_id is not None or contact_id is not None)))
        def read(db):
            clauses, args = ['c.owner_id=?'], [owner]
            reviewed=self._exists(db,'contact_book_review')
            join=(' LEFT JOIN contact_book_review r ON r.owner_id=c.owner_id AND r.contact_id=c.contact_id ' if reviewed else ' ')
            # Exact owner lookups and category membership must remain reachable
            # for revocation. Cleaning the owner's book is not a permissions edit.
            if reviewed and category_id is None and contact_id is None:
                clauses.append('COALESCE(r.hidden,0)=0')
            if query:
                clauses.append("""(instr(c.name_fold,?)>0 OR instr(coalesce(c.username_fold,''),?)>0
                    OR EXISTS(SELECT 1 FROM contact_directory_sources s WHERE s.owner_id=c.owner_id
                    AND s.contact_id=c.contact_id AND instr(s.name_fold,?)>0)
                    OR EXISTS(SELECT 1 FROM contact_confirmed_names n WHERE n.owner_id=c.owner_id AND n.contact_id=c.contact_id AND instr(n.name_fold,?)>0))""")
                args += [query, query, query, query]
                if reviewed:
                    clauses[-1]='('+clauses[-1]+' OR instr(COALESCE(r.name_fold,\'\'),?)>0)'
                    args.append(query)
            if category_id is not None:
                _require(db.execute('SELECT 1 FROM contact_categories WHERE owner_id=? AND category_id=?',
                    (owner,category_id)).fetchone() is not None, 'contact_unknown_category')
                clauses.append('EXISTS(SELECT 1 FROM contact_category_members m WHERE m.owner_id=c.owner_id AND m.contact_id=c.contact_id AND m.category_id=?)')
                args.append(category_id)
            if uncategorized:
                clauses.append('NOT EXISTS(SELECT 1 FROM contact_category_members m WHERE m.owner_id=c.owner_id AND m.contact_id=c.contact_id)')
            if contact_id is not None:
                self._card(db,owner,contact_id);clauses.append('c.contact_id=?');args.append(contact_id)
            where = ' AND '.join(clauses)
            table=' FROM contact_directory c'+join+'WHERE '+where
            sort="COALESCE(NULLIF(r.name_fold,''),c.name_fold)" if reviewed else 'c.name_fold'
            total = db.execute('SELECT count(*)'+table,args).fetchone()[0]
            rows = db.execute('SELECT c.*'+table+' ORDER BY '+sort+',c.contact_id LIMIT ? OFFSET ?',(*args,limit,offset)).fetchall()
            return {'items':[self._item(db,owner,row) for row in rows],
                'categories':self._categories(db,owner),'total':total,'offset':offset,'limit':limit,
                'next_offset':offset+limit if offset+limit<total else None,'revision':self._revision(db,owner)}
        return self._read(owner,read,missing={'items':[],'categories':[],'total':0,'offset':offset,'limit':limit,'next_offset':None,'revision':0})

    def get(self, owner, contact_id):
        return self._read(owner,lambda db:self._item(db,owner,self._card(db,owner,contact_id),detail=True))

    def privacy_candidates(self, owner, *, query=''):
        """Bounded owner UI metadata only; no disclosure lease is produced."""
        query=_text(query,100,empty=True).removeprefix('@').casefold()
        def read(db):
            rows=db.execute('''SELECT c.* FROM contact_directory c WHERE c.owner_id=?
                AND c.telegram_user_id IS NOT NULL ORDER BY c.name_fold,c.contact_id LIMIT ?''',
                (owner,MAX_CONTACTS)).fetchall()
            result=[]
            for row in rows:
                item=self._item(db,owner,row)
                if not (item['connection_ids'] or item['telegram_selected']):continue
                if query and query not in item['confirmed_name'].casefold() and query not in row['name_fold'] and query not in (row['username_fold'] or ''):
                    if not db.execute('''SELECT 1 FROM contact_directory_sources WHERE owner_id=?
                        AND contact_id=? AND instr(name_fold,?)>0 LIMIT 1''',
                        (owner,row['contact_id'],query)).fetchone():continue
                result.append(item)
            return result
        return self._read(owner,read,missing=[])

    def category_save(self, owner, *, name, expected_revision, category_id=None, style=None, priority=None):
        name = _text(name,80)
        _require(style is None or isinstance(style,str) and style in {'auto','friendly','business','formal','organizer'})
        _require(priority is None or type(priority) is int and 0 <= priority <= 1000)
        if category_id is not None: _identifier(category_id)
        def change(db):
            self._expect(db,owner,expected_revision)
            duplicate = db.execute('SELECT category_id FROM contact_categories WHERE owner_id=? AND name_fold=?',
                (owner,name.casefold())).fetchone()
            _require(duplicate is None or duplicate[0]==category_id,'contact_category_exists')
            identifier=category_id or uuid.uuid4().hex
            if category_id is None:
                _require(db.execute('SELECT count(*) FROM contact_categories WHERE owner_id=?',(owner,)).fetchone()[0]<MAX_CATEGORIES,'contact_category_limit')
                db.execute('INSERT INTO contact_categories VALUES(?,?,?,?)',(owner,identifier,name,name.casefold()))
            else:
                _require(db.execute('UPDATE contact_categories SET name=?,name_fold=? WHERE owner_id=? AND category_id=?',
                    (name,name.casefold(),owner,identifier)).rowcount==1,'contact_unknown_category')
            previous = db.execute('SELECT style,priority FROM contact_category_style WHERE owner_id=? AND category_id=?',
                (owner,identifier)).fetchone()
            db.execute('INSERT OR REPLACE INTO contact_category_style VALUES(?,?,?,?)',
                (owner,identifier,style if style is not None else previous[0] if previous else 'auto',
                 priority if priority is not None else previous[1] if previous else 0))
            self._invalidate_styles(db,owner)
            self._bump(db,owner)
            return {'category_id':identifier,'revision':self._revision(db,owner)}
        return self._run(owner,change)

    def category_delete(self, owner, category_id, *, expected_revision):
        _identifier(category_id)
        def change(db):
            self._expect(db,owner,expected_revision)
            _require(db.execute('DELETE FROM contact_categories WHERE owner_id=? AND category_id=?',
                (owner,category_id)).rowcount==1,'contact_unknown_category')
            db.execute('DELETE FROM contact_category_members WHERE owner_id=? AND category_id=?',(owner,category_id))
            db.execute('DELETE FROM contact_category_style WHERE owner_id=? AND category_id=?',(owner,category_id))
            self._invalidate_styles(db,owner)
            self._bump(db,owner);return self._revision(db,owner)
        return self._run(owner,change)

    def category_members(self, owner, category_id, *, add_ids=(), remove_ids=(), expected_revision):
        _identifier(category_id)
        _require(isinstance(add_ids,(list,tuple)) and isinstance(remove_ids,(list,tuple))
            and len(add_ids)+len(remove_ids)<=MAX_BULK)
        added,removed=set(map(_identifier,add_ids)),set(map(_identifier,remove_ids))
        _require(not added.intersection(removed))
        def change(db):
            self._expect(db,owner,expected_revision)
            _require(db.execute('SELECT 1 FROM contact_categories WHERE owner_id=? AND category_id=?',
                (owner,category_id)).fetchone() is not None,'contact_unknown_category')
            for identifier in added|removed:self._card(db,owner,identifier)
            db.executemany('INSERT OR IGNORE INTO contact_category_members VALUES(?,?,?)',
                ((owner,category_id,value) for value in added))
            db.executemany('DELETE FROM contact_category_members WHERE owner_id=? AND category_id=? AND contact_id=?',
                ((owner,category_id,value) for value in removed))
            self._invalidate_styles(db,owner)
            self._bump(db,owner);return self._revision(db,owner)
        return self._run(owner,change)

    def delete_import(self, owner, *, source_id, expected_revision):
        """Remove exactly one metadata export; never remove dialogue/archive data."""
        _require(isinstance(source_id,str) and re.fullmatch('[a-f0-9]{64}',source_id) is not None)
        def change(db):
            self._expect(db,owner,expected_revision)
            ids=[r[0] for r in db.execute('''SELECT DISTINCT contact_id FROM contact_directory_sources
                WHERE owner_id=? AND source='telegram_export' AND source_key LIKE ?''',(owner,source_id+':%'))]
            db.execute("DELETE FROM contact_directory_sources WHERE owner_id=? AND source='telegram_export' AND source_key LIKE ?",
                (owner,source_id+':%'))
            removed=0
            for identifier in ids:
                remaining=db.execute('SELECT 1 FROM contact_directory_sources WHERE owner_id=? AND contact_id=? LIMIT 1',
                    (owner,identifier)).fetchone()
                if remaining is None:
                    # No selected/live source exists: this card cannot carry a
                    # grant or a verified connection. Remove its category links.
                    db.execute('DELETE FROM contact_category_members WHERE owner_id=? AND contact_id=?',(owner,identifier))
                    db.execute('DELETE FROM contact_confirmed_names WHERE owner_id=? AND contact_id=?',(owner,identifier))
                    removed+=db.execute('DELETE FROM contact_directory WHERE owner_id=? AND contact_id=?',
                        (owner,identifier)).rowcount
                else:
                    phone=db.execute('''SELECT phone FROM contact_directory_sources WHERE owner_id=?
                        AND contact_id=? AND phone IS NOT NULL LIMIT 1''',(owner,identifier)).fetchone()
                    db.execute('UPDATE contact_directory SET phone=? WHERE owner_id=? AND contact_id=?',
                        (phone[0] if phone else None,owner,identifier))
            if ids:self._bump(db,owner)
            return {'removed':removed,'revision':self._revision(db,owner)}
        return self._run(owner,change)
