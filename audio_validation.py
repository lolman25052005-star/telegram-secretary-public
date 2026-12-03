"""Bounded structural inspection of ordinary single-stream Ogg/Opus voice notes.

No codec, subprocess, network or credential access. This is not a full decoder.
Packet TOC durations bound encoded audio independently of sender metadata and
the final granule. Unusual/chained/multichannel streams fail closed.
"""
from dataclasses import dataclass
import struct


class VoiceRejected(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise VoiceRejected(code)


def _crc_table():
    result = []
    for value in range(256):
        value <<= 24
        for _ in range(8):
            value = ((value << 1) ^ (0x04C11DB7 if value & 0x80000000 else 0)) & 0xFFFFFFFF
        result.append(value)
    return tuple(result)


CRC_TABLE = _crc_table()


def ogg_crc(data):
    value = 0
    for byte in data:
        value = ((value << 8) ^ CRC_TABLE[((value >> 24) ^ byte) & 255]) & 0xFFFFFFFF
    return value


def packet_samples(packet):
    require(bool(packet), "empty_opus_packet")
    config, code = packet[0] >> 3, packet[0] & 3
    if config >= 16:
        samples = 120 << (config & 3)
    elif config >= 12:
        samples = 480 << (config & 1)
    else:
        samples = 2880 if config & 3 == 3 else 480 << (config & 3)
    if code == 0:
        frames = 1
    elif code in (1, 2):
        require(len(packet) >= 2, "truncated_opus_packet")
        frames = 2
    else:
        require(len(packet) >= 2, "truncated_opus_packet")
        frames = packet[1] & 63
    require(1 <= frames <= 48 and frames * samples <= 5760, "invalid_opus_duration")
    return frames * samples


def validate_opus_tags(packet):
    """Validate bounded vendor/comment framing; trailing OpusTags padding is valid."""
    require(len(packet) >= 16 and packet[:8] == b"OpusTags", "missing_opus_tags")
    vendor_size = int.from_bytes(packet[8:12], "little")
    require(vendor_size <= len(packet) - 16, "invalid_opus_tags")
    cursor = 12 + vendor_size
    count = int.from_bytes(packet[cursor:cursor + 4], "little")
    cursor += 4
    require(count <= (len(packet) - cursor) // 4, "invalid_opus_tags")
    for _ in range(count):
        require(cursor + 4 <= len(packet), "invalid_opus_tags")
        size = int.from_bytes(packet[cursor:cursor + 4], "little")
        cursor += 4
        require(size <= len(packet) - cursor, "invalid_opus_tags")
        cursor += size


@dataclass(frozen=True)
class AudioInfo:
    duration_seconds: float
    encoded_seconds: float
    size_bytes: int
    filename: str = "voice.ogg"
    content_type: str = "audio/ogg"


def _inspect_ogg_opus(data, *, max_bytes, max_seconds, allow_missing_eos=False):
    require(type(data) is bytes and 0 < len(data) <= max_bytes, "voice_size_limit")
    offset = 0
    serial = None
    sequence = 0
    pending = bytearray()
    packet_index = 0
    total_samples = 0
    pre_skip = 0
    final_granule = None
    previous_granule = 0
    ended = False
    last_page_offset = 0
    last_granule = None
    while offset < len(data):
        require(not ended and offset + 27 <= len(data), "invalid_ogg_page")
        header = data[offset:offset + 27]
        require(header[:4] == b"OggS" and header[4] == 0, "unsupported_voice_format")
        flags = header[5]
        require(flags & ~7 == 0, "invalid_ogg_flags")
        granule, page_serial, page_sequence, checksum = struct.unpack_from("<QIII", header, 6)
        count = header[26]
        segments = data[offset + 27:offset + 27 + count]
        require(len(segments) == count, "truncated_ogg_page")
        length = 27 + count + sum(segments)
        require(offset + length <= len(data), "truncated_ogg_page")
        page = bytearray(data[offset:offset + length])
        page[22:26] = b"\0" * 4
        require(ogg_crc(page) == checksum, "invalid_ogg_checksum")
        if serial is None:
            require(flags & 2 and not flags & 1 and page_sequence == 0, "invalid_ogg_start")
            serial = page_serial
        else:
            require(not flags & 2 and page_serial == serial, "multiple_ogg_streams")
        require(page_sequence == sequence, "missing_ogg_page")
        require(bool(flags & 1) == bool(pending), "invalid_ogg_continuation")
        sequence += 1
        cursor = offset + 27 + count
        for size in segments:
            pending.extend(data[cursor:cursor + size])
            cursor += size
            require(len(pending) <= 65536, "oversized_opus_packet")
            if size == 255:
                continue
            packet = bytes(pending)
            pending.clear()
            if packet_index == 0:
                require(len(packet) == 19 and packet[:8] == b"OpusHead"
                        and packet[8] == 1 and packet[9] in (1, 2) and packet[18] == 0,
                        "unsupported_opus_header")
                pre_skip = int.from_bytes(packet[10:12], "little")
            elif packet_index == 1:
                validate_opus_tags(packet)
            else:
                total_samples += packet_samples(packet)
                # Count encoded samples too: fake sender duration/granules cannot
                # hide a very long low-bitrate recording from this limit.
                require(total_samples <= (max_seconds + 0.12) * 48000 + pre_skip,
                        "voice_duration_limit")
            packet_index += 1
        if granule != 0xFFFFFFFFFFFFFFFF:
            require(granule >= previous_granule, "invalid_ogg_granule")
            previous_granule = granule
        ended = bool(flags & 4)
        if ended:
            require(not pending and granule != 0xFFFFFFFFFFFFFFFF, "invalid_ogg_end")
            final_granule = granule
        last_page_offset = offset
        last_granule = granule
        offset += length
    require((ended or allow_missing_eos) and packet_index >= 3 and not pending,
            "incomplete_ogg_stream")
    if not ended:
        require(last_granule != 0xFFFFFFFFFFFFFFFF, "invalid_ogg_end")
        final_granule = last_granule
    require(pre_skip < final_granule <= total_samples, "invalid_opus_granule")
    duration = (final_granule - pre_skip) / 48000
    require(0 < duration <= max_seconds, "voice_duration_limit")
    return AudioInfo(duration, total_samples / 48000, len(data)), last_page_offset, ended


def inspect_ogg_opus(data, *, max_bytes, max_seconds):
    """Strict inspection: a complete stream must contain its EOS marker."""
    return _inspect_ogg_opus(data, max_bytes=max_bytes, max_seconds=max_seconds)[0]


def normalize_telegram_ogg_opus(data, *, max_bytes, max_seconds):
    """Return (upload bytes, AudioInfo), repairing only an absent final EOS flag.

    Telegram can archive complete pages/packets with a valid final granule but
    no EOS marker. Validate every existing framing/CRC/duration guard first,
    then mark only that last page and update its CRC in memory. The original
    bytes are never changed. Partial pages/packets and unknown final granules
    remain errors; this does not recover truncated audio or merge streams.
    """
    audio, offset, ended = _inspect_ogg_opus(data, max_bytes=max_bytes,
        max_seconds=max_seconds, allow_missing_eos=True)
    if ended:
        return data, audio
    normalized = bytearray(data)
    normalized[offset + 5] |= 4
    normalized[offset + 22:offset + 26] = b"\0" * 4
    normalized[offset + 22:offset + 26] = struct.pack("<I", ogg_crc(normalized[offset:]))
    normalized = bytes(normalized)
    # Re-enter the public strict validator before anything reaches a provider.
    return normalized, inspect_ogg_opus(normalized, max_bytes=max_bytes, max_seconds=max_seconds)
