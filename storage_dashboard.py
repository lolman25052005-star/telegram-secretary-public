"""Owner storage metadata and deletion of explicitly selected inactive media only.

Never enumerate the host filesystem, expose absolute paths, follow links, or
offer database/credentials/backups for deletion. No automatic deletion occurs.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat
import time


class StorageRefused(ValueError):
    pass


def require(ok):
    if not ok:
        raise StorageRefused('storage_changed')


def regular(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, 'st_file_attributes', 0) & 0x400)


def signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def directory(path):
    path = Path(path).absolute()
    require('..' not in path.parts)
    for part in reversed((path, *path.parents)):
        info = part.lstat()
        require(stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
                and not getattr(info, 'st_file_attributes', 0) & 0x400)
    return path


@dataclass(frozen=True)
class FileSelection:
    category: str
    name: str
    identity: tuple


class StorageDashboard:
    # Only files already in fixed application-owned folders can be selected.
    FOLDERS = {'media': 'media', 'report': 'reports', 'export': 'exports'}
    MIN_AGE = 86400
    MAX_ENTRIES = 500

    def __init__(self, data_dir, *, clock=time.time):
        self.data_dir = Path(data_dir)
        self.clock = clock

    def snapshot(self):
        root = directory(self.data_dir)
        disk = shutil.disk_usage(root)
        items, total, visited, truncated = [], {'archive_bytes': 0, 'report_bytes': 0, 'temporary_bytes': 0, 'export_file_bytes': 0}, 0, False
        now = self.clock()
        for category, folder in self.FOLDERS.items():
            child = root / folder
            if not child.exists():
                continue
            try:
                directory(child)
            except (OSError, StorageRefused):
                continue
            with os.scandir(child) as entries:
                for entry in entries:
                    visited += 1
                    if visited > self.MAX_ENTRIES:
                        truncated = True
                        break
                    # Windows DirEntry's cached metadata omits the link count
                    # (st_nlink=0). An actual lstat preserves hardlink rejection
                    # and the identity required for later exact-file deletion.
                    try:
                        info = Path(entry.path).lstat()
                    except FileNotFoundError:
                        continue
                    if not regular(info):
                        continue
                    selected = FileSelection(category, entry.name, signature(info))
                    allowed = self.allowed_name(selected)
                    key = {'media':'temporary_bytes','report':'report_bytes','export':'export_file_bytes'}[category]
                    total[key] += info.st_size
                    items.append({'selection': selected, 'name': entry.name, 'kind': category,
                                  'bytes': info.st_size, 'created_at': info.st_mtime,
                                  'can_delete': allowed and info.st_mtime <= now - self.MIN_AGE})
            if truncated:
                break
        db = root / 'secretary.db'
        for candidate in (db, root / 'secretary.db-wal', root / 'secretary.db-shm'):
            try:
                info = candidate.lstat()
                if regular(info):
                    total['archive_bytes'] += info.st_size
            except FileNotFoundError:
                pass
        return {'disk': {'total_bytes': disk.total, 'used_bytes': disk.used, 'free_bytes': disk.free},
                'memory': memory_usage(), 'items': sorted(items, key=lambda x: (-x['bytes'], x['name'])),
                'totals': total, 'truncated': truncated,
                'note': 'Показаны файлы секретаря. База переписок и ключи защищены от удаления. Файлы моложе суток не удаляются.'}

    @staticmethod
    def allowed_name(selection):
        if selection.category == 'media':
            return re.fullmatch(r'[0-9]+_[0-9]+\.[a-z0-9]{1,8}', selection.name) is not None
        return re.fullmatch(r'(?:dialog|report|summary)[-_][a-zA-Z0-9_-]+\.(?:txt|html|pdf)', selection.name) is not None

    def delete(self, selection):
        require(isinstance(selection, FileSelection) and selection.category in self.FOLDERS
                and self.allowed_name(selection))
        root = directory(self.data_dir)
        parent = directory(root / self.FOLDERS[selection.category])
        path = parent / selection.name
        info = path.lstat()
        require(regular(info) and signature(info) == selection.identity
                and info.st_mtime <= self.clock() - self.MIN_AGE)
        if os.name == 'posix':
            # Anchor the final operation to an opened, no-follow parent dir.
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                require(os.fstat(fd).st_ino == parent.lstat().st_ino)
                latest = os.stat(selection.name, dir_fd=fd, follow_symlinks=False)
                require(regular(latest) and signature(latest) == selection.identity)
                os.unlink(selection.name, dir_fd=fd)
            finally:
                os.close(fd)
        else:
            directory(parent)
            require(signature(path.lstat()) == selection.identity)
            path.unlink()


def memory_usage():
    try:
        used = int(Path('/sys/fs/cgroup/memory.current').read_text())
        maximum = Path('/sys/fs/cgroup/memory.max').read_text().strip()
        return {'used_bytes': used, 'total_bytes': int(maximum) if maximum.isdigit() else None,
                'scope': 'container'}
    except (OSError, ValueError):
        return {'used_bytes': None, 'total_bytes': None, 'scope': 'unavailable'}
