"""Publish a complete, owner-prepared group timetable into the bot's private volume."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from datetime import datetime, timedelta

from group_schedule_source import MOSCOW, Schedule

MAX_SNAPSHOT = 3 * 1024 * 1024
MAX_CATALOG = 3 * MAX_SNAPSHOT + 1024


def parse_snapshot(raw):
    schedule = Schedule.from_dict(raw)
    if not schedule.lessons or any(row.group != 'Наша группа' for row in schedule.lessons):
        raise ValueError('expected a complete export for our group')
    return schedule


def unpack(raw):
    if isinstance(raw, dict) and raw.get('schema') == 'group-schedule-v1':
        items = raw.get('snapshots')
        if not isinstance(items, list) or not 1 <= len(items) <= 3:
            raise ValueError('invalid group schedule catalog')
        return [(parse_snapshot(item), item) for item in items]
    return [(parse_snapshot(raw), raw)]


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def publish(path, payload, digest):
    import fcntl

    if len(payload) > MAX_SNAPSHOT or hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError('incomplete upload')
    raw = json.loads(payload.decode('utf-8-sig'))
    new = parse_snapshot(raw)
    now = datetime.now(MOSCOW)
    if new.updated_at > now + timedelta(minutes=10):
        raise ValueError('future update timestamp')
    if not path.is_absolute() or path.is_symlink() or path.parent.is_symlink():
        raise ValueError('invalid schedule path')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (path.parent / '.group-schedule.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = []
        if path.exists():
            with path.open('rb') as source:
                old = source.read(MAX_CATALOG + 1)
            if len(old) > MAX_CATALOG:
                raise ValueError('invalid old schedule')
            existing = unpack(json.loads(old))
        survivors = []
        for table, item in existing:
            overlaps = table.semester_start <= new.semester_end and new.semester_start <= table.semester_end
            if not overlaps:
                survivors.append((table, item))
                continue
            if encode(item) == encode(raw):
                return 'already installed'
            if (new.updated_at <= table.updated_at or new.semester_start > table.semester_start
                    or new.semester_end < table.semester_end
                    or len(new.lessons) < len(table.lessons) * 0.8):
                raise ValueError('outdated or partial replacement; previous timetable retained')
        survivors.append((new, raw))
        survivors.sort(key=lambda pair: pair[0].semester_start)
        while len(survivors) > 3:
            if survivors[0][0].semester_end >= now.date() or survivors[0][0] is new:
                raise ValueError('too many current or future semesters')
            survivors.pop(0)
        data = encode({'schema': 'group-schedule-v1', 'snapshots': [v for _, v in survivors]})
        if len(data) > MAX_CATALOG:
            raise ValueError('group schedule catalog too large')
        fd, name = tempfile.mkstemp(dir=path.parent, prefix='.group-schedule-')
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(name, path)
            dirfd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        finally:
            Path(name).unlink(missing_ok=True)
    return f'installed {len(new.lessons)} lessons, {new.semester_start} to {new.semester_end}'


if __name__ == '__main__':
    try:
        print(publish(Path(os.environ['STUDY_GROUP_TIMETABLE']),
                      sys.stdin.buffer.read(MAX_SNAPSHOT + 1), sys.argv[1]))
    except (ValueError, OSError, KeyError, IndexError) as exc:
        sys.exit(f'Cannot update timetable: {type(exc).__name__}')
