"""Bounded archive writes using PTB's public, internally buffered download API."""
import asyncio
import io
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile


MEDIA_DIR = Path('data') / 'media'
VOICE_MAX_BYTES = 8 * 1024 * 1024
# Telegram's cloud Bot API/PTB FILESIZE_DOWNLOAD ceiling is decimal 20 MB.
MEDIA_MAX_BYTES = 20_000_000
ARCHIVE_TIMEOUT_SECONDS = 30
REQUEST_TIMEOUTS = dict(read_timeout=20, write_timeout=20, connect_timeout=10, pool_timeout=5)
ARCHIVE_MAX_BYTES = 1024 * 1024 * 1024
ARCHIVE_MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024
ARCHIVE_MAX_FILES = 10_000
_ADMISSION_LOCK = asyncio.Lock()
_RESERVED_BYTES = {}


class MediaRejected(Exception):
    pass


def require(condition):
    if not condition:
        raise MediaRejected('media_rejected')


def identifier(value):
    require(isinstance(value, str) and 0 < len(value) <= 512
            and value.isascii() and all(32 < ord(char) < 127 for char in value))
    return value


def declared_size(value, maximum, *, required=False):
    if value is None and not required:
        return None
    require(type(value) is int and 0 < value <= maximum)
    return value


def selected_media(message):
    for kind, extension in (('voice', '.ogg'), ('video_note', '.mp4'), ('photo', '.jpg'),
                            ('video', '.mp4'), ('audio', '.mp3'), ('document', '.bin')):
        value = getattr(message, kind, None)
        if not value:
            continue
        entity = value[-1] if kind == 'photo' else value
        if kind == 'document':
            filename = getattr(entity, 'file_name', None)
            if isinstance(filename, str) and len(filename) <= 1024:
                suffix = Path(filename).suffix
                if re.fullmatch(r'\.[A-Za-z0-9]{1,10}', suffix):
                    extension = suffix
        return kind, extension, entity
    return None, None, None


def checked_directory():
    absolute = MEDIA_DIR.absolute()
    require('..' not in absolute.parts)
    # Validate existing ancestors before mkdir, including Windows junctions.
    def check_existing():
        for path in reversed((absolute, *absolute.parents)):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            require(stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
                    and not getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))
    check_existing()
    absolute.mkdir(parents=True, exist_ok=True, mode=0o700)
    check_existing()
    return absolute


async def reserve_archive(directory, maximum):
    """Bound aggregate storage before download; preserve all existing archives.

    All archive writers share this process/lock. In-flight files may be counted
    both on disk and by their reservation; this is deliberately conservative.
    Other processes writing the same volume remain outside this local quota.
    """
    async with _ADMISSION_LOCK:
        used = count = 0
        with os.scandir(directory) as entries:
            for entry in entries:
                count += 1
                require(count < ARCHIVE_MAX_FILES)
                # Windows DirEntry.stat may omit link counts; lstat fetches the
                # complete identity without following symlinks/junctions.
                info = Path(entry.path).lstat()
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                        and not getattr(info, 'st_file_attributes', 0)
                        & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))
                used += info.st_size
                require(used <= ARCHIVE_MAX_BYTES)
        key = str(directory)
        reserved = _RESERVED_BYTES.get(key, 0)
        require(used + reserved + maximum <= ARCHIVE_MAX_BYTES)
        free = shutil.disk_usage(directory).free
        require(free - reserved - maximum >= ARCHIVE_MIN_FREE_BYTES)
        _RESERVED_BYTES[key] = reserved + maximum
        return key, maximum


async def release_archive(reservation):
    if reservation is not None:
        async with _ADMISSION_LOCK:
            key, maximum = reservation
            remaining = _RESERVED_BYTES[key] - maximum
            if remaining:
                _RESERVED_BYTES[key] = remaining
            else:
                del _RESERVED_BYTES[key]


class LimitedWriter(io.BufferedIOBase):
    """Reject excessive bytes before disk write; PTB already buffered those bytes."""
    def __init__(self, target, maximum):
        self.target = target
        self.maximum = maximum
        self.count = 0

    def writable(self):
        return True

    def write(self, data):
        require(not self.closed)
        view = memoryview(data).cast('B')
        require(self.count + view.nbytes <= self.maximum)
        written = self.target.write(view)
        require(written == view.nbytes)
        self.count += written
        return written

    def flush(self):
        if not self.closed:
            self.target.flush()


async def archive_media(message, context):
    kind, extension, entity = selected_media(message)
    if kind is None:
        return None, None
    temporary = None
    temporary_identity = None
    reservation = None
    try:
        speech_media = kind in ('voice', 'video_note', 'video')
        maximum = VOICE_MAX_BYTES if speech_media else MEDIA_MAX_BYTES
        # No directory, temporary file or Telegram request before early refusal.
        declared = declared_size(getattr(entity, 'file_size', None), maximum, required=speech_media)
        file_id = identifier(entity.file_id)
        unique_id = identifier(entity.file_unique_id)
        chat_id, message_id = message.chat.id, message.message_id
        require(type(chat_id) is int and -(2**63) < chat_id < 2**63 and chat_id != 0
                and type(message_id) is int and 0 < message_id < 2**63)
        async with asyncio.timeout(ARCHIVE_TIMEOUT_SECONDS):
            remote = await context.bot.get_file(file_id, **REQUEST_TIMEOUTS)
            identifier(remote.file_id)
            require(identifier(remote.file_unique_id) == unique_id)
            actual_declared = declared_size(remote.file_size, maximum)
            require(declared is None or actual_declared is None or declared == actual_declared)
            expected = declared if declared is not None else actual_declared
            directory = checked_directory()
            target = directory / f'{chat_id}_{message_id}{extension}'
            require(not target.exists() and not target.is_symlink())
            reservation = await reserve_archive(directory, expected if expected is not None else maximum)
            descriptor, name = tempfile.mkstemp(prefix=f'.{chat_id}_{message_id}-', suffix='.part', dir=directory)
            temporary = Path(name)
            info = os.fstat(descriptor)
            temporary_identity = info.st_dev, info.st_ino
            try:
                file = os.fdopen(descriptor, 'wb')
            except BaseException:
                os.close(descriptor)
                raise
            with file:
                with LimitedWriter(file, expected if expected is not None else maximum) as writer:
                    # Public PTB method retrieves the whole body before writer.write;
                    # this is a disk bound, not a streaming/network memory guarantee.
                    await remote.download_to_memory(writer, **REQUEST_TIMEOUTS)
                    require(0 < writer.count <= maximum and (expected is None or writer.count == expected))
                    writer.flush()
                    os.fsync(file.fileno())
            require(checked_directory() == directory)
            info = temporary.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and (info.st_dev, info.st_ino) == temporary_identity)
            # Atomic publication without replacing an existing archive. Both names
            # are on the same filesystem; unlink the temporary name before return.
            os.link(temporary, target)
            temporary.unlink()
            temporary = None
            return kind, str(target)
    except asyncio.CancelledError:
        raise
    except Exception:
        print('Media archive unavailable; message text retained.')
        return kind, None
    finally:
        if temporary is not None:
            try:
                info = temporary.lstat()
                if (info.st_dev, info.st_ino) == temporary_identity:
                    temporary.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                print('Media temporary cleanup unavailable.')
        await release_archive(reservation)
