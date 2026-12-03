"""Read only the already archived voice file; never accept a sender URL/path."""
import asyncio
import os
from pathlib import Path
import stat

from audio_validation import VoiceRejected, require
from storage import get_message
from voice_pipeline import VoiceDescriptor


def descriptor(message):
    source = next((kind for kind in ('voice','video_note','video') if getattr(message,kind,None)), None)
    require(source is not None, 'unsupported_voice_format')
    voice = getattr(message, source)
    duration = voice.duration
    if hasattr(duration, "total_seconds"):
        duration = duration.total_seconds()
    return VoiceDescriptor(message.business_connection_id, message.chat.id, message.message_id,
                           voice.file_id, voice.file_unique_id, voice.file_size,
                           duration, getattr(voice, 'mime_type', None), source)


def _read_archive(voice, max_bytes):
    # Imported here to keep the audio validator independent of archive/config I/O.
    from media_archive import MEDIA_DIR
    row = get_message(voice.chat_id, voice.message_id)
    require(row is not None and row["business_connection_id"] == voice.business_connection_id
            and not row["deleted"] and row["media_type"] == voice.source
            and isinstance(row["media_path"], str), "voice_archive_unavailable")
    base = Path(MEDIA_DIR).resolve(strict=True)
    path = Path(row["media_path"])
    require(".." not in path.parts, "voice_archive_path_refused")
    path = path.absolute()
    # Refuse another drive/UNC share before probing any of its metadata.
    require(Path(path.anchor) == Path(base.anchor), "voice_archive_path_refused")
    # Windows 8.3 aliases and long names can identify the same archive directory
    # without sharing a lexical prefix. Inspect ORIGINAL components before any
    # resolve could erase a symlink/junction, then locate the root by file identity.
    for part in (path, *path.parents):
        metadata = part.lstat()
        reparse = (getattr(metadata, "st_file_attributes", 0)
                   & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        require(not stat.S_ISLNK(metadata.st_mode) and not reparse, "voice_archive_path_refused")
        if part.samefile(base):
            break
    else:
        raise VoiceRejected("voice_archive_path_refused")
    resolved = path.resolve(strict=True)
    require(resolved.is_relative_to(base) and resolved != base, "voice_archive_path_refused")
    with path.open("rb") as source:
        info = os.fstat(source.fileno())
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= max_bytes
                and info.st_size == voice.declared_bytes, "voice_size_limit")
        data = source.read(max_bytes + 1)
    require(len(data) == voice.declared_bytes, "voice_size_mismatch")
    return data


async def archived_voice_bytes(voice, max_bytes):
    try:
        return await asyncio.to_thread(_read_archive, voice, max_bytes)
    except VoiceRejected:
        raise
    except Exception:
        raise VoiceRejected("voice_archive_unavailable") from None
