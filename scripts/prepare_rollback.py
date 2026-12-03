"""Explicit offline rollback compatibility; never changes global feature flags.

5699c8a has no live style collector. 951a972 has one, but only understands the
per-dialogue personalization enabled flag. Preparing that older target disables
personalization for precisely the dialogues whose owner disabled adaptation.
The prior override is journalled and may be explicitly restored on re-upgrade.
Run against a verified database copy first, with application writers stopped.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

TARGETS = {
    '5699c8ab0fbb0300e6355f62c9f0559c3e189ba7': False,
    '951a972ce6586b514f5d8cd10f4b6842f4eebcdb': True,
}


def prepare(database, target_commit, *, apply=False):
    if target_commit not in TARGETS:
        raise ValueError('Rollback target has no verified compatibility policy.')
    path = Path(database)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Expected an existing regular database.')
    with closing(sqlite3.connect(path.resolve().as_uri() + ('?mode=rw' if apply else '?mode=ro'),
                                uri=True, timeout=5)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('Database integrity check failed.')
        if not TARGETS[target_commit]:
            return {'target_commit': target_commit, 'target_has_collector': False,
                    'affected_dialogues': 0, 'applied': apply}
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'personalization_policy', 'style_adaptation_state'} <= tables:
            return {'target_commit': target_commit, 'target_has_collector': True,
                    'affected_dialogues': 0, 'applied': apply}
        if apply:
            db.execute('BEGIN IMMEDIATE')
        rows = db.execute('''SELECT p.owner_id,p.connection_id,p.chat_id,p.revision,p.config
            FROM personalization_policy p JOIN style_adaptation_state a
              ON p.owner_id=a.owner_id AND p.connection_id=a.connection_id AND p.chat_id=a.chat_id
            WHERE a.enabled=0''').fetchall()
        changes = []
        for owner, connection, chat, revision, raw in rows:
            config = json.loads(raw)
            if config.get('enabled') is False:
                continue
            changes.append((owner, connection, chat, revision, config))
        if apply:
            db.execute('''CREATE TABLE IF NOT EXISTS rollback_adaptation_controls (
                owner_id INTEGER NOT NULL,connection_id TEXT NOT NULL,chat_id INTEGER NOT NULL,
                target_commit TEXT NOT NULL,prior_enabled TEXT NOT NULL,prepared_revision INTEGER NOT NULL,
                PRIMARY KEY(owner_id,connection_id,chat_id))''')
            for owner, connection, chat, revision, config in changes:
                prior = json.dumps(config.get('enabled'))
                config['enabled'] = False
                db.execute('INSERT OR REPLACE INTO rollback_adaptation_controls VALUES(?,?,?,?,?,?)',
                           (owner, connection, chat, target_commit, prior, revision + 1))
                db.execute('''UPDATE personalization_policy SET revision=revision+1,config=?
                    WHERE owner_id=? AND connection_id=? AND chat_id=? AND revision=?''',
                    (json.dumps(config,ensure_ascii=False,separators=(',', ':')),owner,connection,chat,revision))
                if 'personalization_drafts' in tables:
                    db.execute("""UPDATE personalization_drafts SET state='cancelled',version=version+1
                        WHERE owner_id=? AND connection_id=? AND chat_id=? AND state IN ('prepared','ready')""",
                        (owner,connection,chat))
            db.commit()
        return {'target_commit': target_commit, 'target_has_collector': True,
                'affected_dialogues': len(changes), 'applied': apply}


def restore(database, *, apply=False):
    """Restore only untouched compatibility overrides, after returning to new code."""
    path = Path(database)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Expected an existing regular database.')
    with closing(sqlite3.connect(path.resolve().as_uri() + ('?mode=rw' if apply else '?mode=ro'),
                                uri=True, timeout=5)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'rollback_adaptation_controls' not in tables:
            return {'restored_dialogues': 0, 'conflicts': 0, 'applied': apply}
        if apply:
            db.execute('BEGIN IMMEDIATE')
        rows = db.execute('''SELECT j.owner_id,j.connection_id,j.chat_id,j.prior_enabled,j.prepared_revision,
            p.revision,p.config FROM rollback_adaptation_controls j JOIN personalization_policy p
            ON p.owner_id=j.owner_id AND p.connection_id=j.connection_id AND p.chat_id=j.chat_id''').fetchall()
        count = conflicts = 0
        for owner, connection, chat, prior, prepared, current, raw in rows:
            config = json.loads(raw)
            if current != prepared or config.get('enabled') is not False:
                conflicts += 1
                continue  # New owner decisions always win over saved rollback metadata.
            count += 1
            if apply:
                config['enabled'] = json.loads(prior)
                db.execute('''UPDATE personalization_policy SET revision=revision+1,config=?
                    WHERE owner_id=? AND connection_id=? AND chat_id=? AND revision=?''',
                    (json.dumps(config,ensure_ascii=False,separators=(',', ':')),owner,connection,chat,current))
                db.execute('DELETE FROM rollback_adaptation_controls WHERE owner_id=? AND connection_id=? AND chat_id=?',
                           (owner,connection,chat))
        if apply:
            db.commit()
        return {'restored_dialogues': count, 'conflicts': conflicts, 'applied': apply}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True, type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--target-commit', choices=tuple(TARGETS))
    group.add_argument('--restore-on-upgrade', action='store_true')
    parser.add_argument('--apply', action='store_true', help='Without this flag, inspect only.')
    args = parser.parse_args(argv)
    value = restore(args.database, apply=args.apply) if args.restore_on_upgrade else prepare(
        args.database,args.target_commit,apply=args.apply)
    print(json.dumps(value))


if __name__ == '__main__':
    main()
