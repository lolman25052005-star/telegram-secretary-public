"""Choose a Telegram presentation for already-authorized, exact file bytes.

This module neither fetches sources nor grants send authority. It never rewrites
the approved artifact. Static JPEG/PNG images get a photo bubble after bounded
validation; other artifacts keep their original document representation. A send
failure never triggers a second delivery using another representation.
"""
import asyncio
import shutil
import struct
import weakref
import zlib

MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 20_000_000
_SLOTS = weakref.WeakKeyDictionary()


def file_reply_recorder(runtime, state, snapshot, privacy, policy, reply_to):
    """Capture the original dialogue boundary before an authorized file-route send."""
    history_epoch = getattr(state, 'history_epoch', 0)
    memory_epoch = getattr(state, 'memory_epoch', 0)

    def record(sent, note, *, current, source_current=None, takeover_note=None):
        message_id = getattr(sent, 'message_id', None)
        if type(message_id) is not int or message_id <= 0:
            return False
        if current():
            key = runtime._dialog_key(state)
            runtime.memory.remember(key, message_id, 'assistant', note)
            runtime._record_assistant(key, sent, note, reply_to=reply_to)
            return True
        if getattr(state, 'memory_epoch', 0) == memory_epoch:
            return False
        return runtime._remember_delivered(state, snapshot, privacy, policy, history_epoch,
            sent, takeover_note or note, reply_to, source_current)
    return record


def _dimensions(width, height):
    # https://core.telegram.org/bots/api#sendphoto; application byte/pixel caps
    # are intentionally below Telegram's maximum photo size.
    return (0 < width and 0 < height and width + height <= 10000
            and max(width, height) <= 20 * min(width, height)
            and width * height <= MAX_PIXELS)


def _jpeg(data):
    if not data.startswith(b'\xff\xd8\xff') or not data.endswith(b'\xff\xd9'):
        return False
    offset, dimensions, scanned, markers = 2, False, False, 0
    while offset < len(data):
        if data[offset] != 255:
            return False
        while offset < len(data) and data[offset] == 255:
            offset += 1
        if offset >= len(data):
            return False
        marker = data[offset]
        offset += 1
        markers += 1
        if markers > 4096:
            return False
        if marker == 0xD9:
            return dimensions and scanned and offset == len(data)
        if marker in {0, 1, 0xD8} or 0xD0 <= marker <= 0xD7:
            return False
        if offset + 2 > len(data):
            return False
        length = int.from_bytes(data[offset:offset+2], 'big')
        if length < 2 or offset + length > len(data):
            return False
        if marker in {0xC0, 0xC2}:
            if dimensions or length < 8 or data[offset+2] != 8:
                return False
            height, width = struct.unpack('>HH', data[offset+3:offset+7])
            components = data[offset+7]
            if components not in {1, 3} or length != 8 + 3 * components or not _dimensions(width, height):
                return False
            dimensions = True
        elif 0xC0 <= marker <= 0xCF and marker not in {0xC4, 0xC8, 0xCC}:
            return False  # Unsupported lossless/arithmetic/frame formats remain files.
        offset += length
        if marker == 0xDA:
            if not dimensions:
                return False
            scanned = True
            # Skip compressed bytes, stuffed FF bytes and restart markers. A
            # bounded, monotonic scan rejects concatenated/trailing images.
            while True:
                start = data.find(b'\xff', offset)
                if start < 0:
                    return False
                next_byte = start + 1
                while next_byte < len(data) and data[next_byte] == 255:
                    next_byte += 1
                if next_byte >= len(data):
                    return False
                if data[next_byte] == 0 or 0xD0 <= data[next_byte] <= 0xD7:
                    offset = next_byte + 1
                    continue
                offset = start
                break
    return False


def _png(data):
    if not data.startswith(b'\x89PNG\r\n\x1a\n'):
        return False
    offset, chunks, image_data = 8, 0, False
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset:offset+4], 'big')
        end = offset + 12 + length
        if end > len(data):
            return False
        kind = data[offset+4:offset+8]
        chunks += 1
        if chunks > 4096 or kind in {b'acTL', b'fcTL', b'fdAT'}:
            return False
        if zlib.crc32(data[offset+4:end-4]) != int.from_bytes(data[end-4:end], 'big'):
            return False
        if chunks == 1:
            if kind != b'IHDR' or length != 13:
                return False
            width, height = struct.unpack('>II', data[offset+8:offset+16])
            if not _dimensions(width, height):
                return False
        elif kind == b'IHDR':
            return False
        if kind == b'IDAT':
            image_data = image_data or length > 0
        if kind == b'IEND':
            return length == 0 and end == len(data) and image_data
        # Unknown critical data is not assumed to be a decodable static image.
        if kind not in {b'IHDR', b'PLTE', b'IDAT'} and (len(kind) != 4 or not kind.isalpha() or not kind[0] & 32):
            return False
        offset = end
    return False


async def delivery_kind(data):
    """Return photo only for a complete, bounded, locally decoded static image.

    Cancellation propagates so the caller cannot send after shutdown. Missing or
    failing local decoding preserves the already-authorized original document.
    No private metadata is logged, and the output bytes are never transformed.
    """
    if type(data) is not bytes or not 0 < len(data) <= MAX_BYTES:
        raise ValueError('file_delivery_invalid_bytes')
    demuxer = 'mjpeg' if _jpeg(data) else 'png_pipe' if _png(data) else None
    if demuxer is None:
        return 'document'
    executable = shutil.which('ffmpeg')
    if not executable:
        return 'document'
    from miniapp_voice import _process
    loop = asyncio.get_running_loop()
    slot = _SLOTS.setdefault(loop, asyncio.Semaphore(1))
    try:
        async with asyncio.timeout(5), slot:
            await _process(executable, ['-nostdin', '-v', 'error', '-xerror',
                '-max_alloc', '16777216', '-threads', '1', '-protocol_whitelist', 'pipe',
                '-probesize', str(MAX_BYTES), '-analyzeduration', '1000000',
                '-err_detect', 'explode', '-f', demuxer, '-i', 'pipe:0',
                '-map', '0:v:0', '-frames:v', '1', '-an', '-sn', '-dn',
                '-threads', '1', '-f', 'null', 'pipe:1'], data, maximum=1024)
    except asyncio.CancelledError:
        raise
    except Exception:
        return 'document'
    return 'photo'


async def send_file(bot, *, data, filename, chat_id, business_connection_id,
                    caption=None, kind='document'):
    """One send, with no intervening await before entering Telegram's method.

    Call delivery_kind first, then recheck the caller's own authority and durable
    sending claim immediately before invoking this helper. Never pass a kind
    supplied by the recipient or model. Errors propagate without a fallback.
    """
    if type(data) is not bytes or not 0 < len(data) <= MAX_BYTES or kind not in {'photo', 'document'}:
        raise ValueError('file_delivery_invalid_bytes')
    if kind == 'photo':
        return await bot.send_photo(chat_id=chat_id, business_connection_id=business_connection_id,
            photo=data, filename=filename, caption=caption, parse_mode=None)
    return await bot.send_document(chat_id=chat_id, business_connection_id=business_connection_id,
        document=data, filename=filename, caption=caption, parse_mode=None,
        disable_content_type_detection=True)
