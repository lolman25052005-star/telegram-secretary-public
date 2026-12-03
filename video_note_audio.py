"""Bounded audio-only decoding of archived Telegram video circles, using pipes.

No frames, thumbnails or decoded files are retained. Input names/URLs are never
accepted. FFmpeg exists in the runtime image already for Mini App voice.
"""
from dataclasses import dataclass
import asyncio
import io
import json
import math
import shutil
import wave

from audio_validation import VoiceRejected, require
from video_decode_limits import DECODER_SLOT


@dataclass(frozen=True)
class VideoNoteAudio:
    duration_seconds: float
    encoded_seconds: float
    filename: str = 'video-note.wav'
    content_type: str = 'audio/wav'


async def decode_video_note(data, *, max_bytes, max_seconds):
    try:
        async with asyncio.timeout(30), DECODER_SLOT:
            return await _decode_video_note(data, max_bytes=max_bytes, max_seconds=max_seconds)
    except TimeoutError:
        raise VoiceRejected('video_note_decode_failed') from None


async def _decode_video_note(data, *, max_bytes, max_seconds):
    require(type(data) is bytes and 0 < len(data) <= max_bytes, 'voice_size_limit')
    require(type(max_seconds) in (int, float) and 0 < max_seconds <= 600, 'voice_duration_limit')
    # Shares the existing pipe/time/output bound and cancellation-safe subprocess
    # teardown; imports neither config nor credentials and makes no network calls.
    from miniapp_voice import _process
    from mp4_preparation import prepare_mp4_async
    probe, decoder = shutil.which('ffprobe'), shutil.which('ffmpeg')
    require(bool(probe and decoder), 'video_decoder_unavailable')
    common = ['-v', 'error', '-max_alloc', '16777216', '-protocol_whitelist', 'pipe',
              '-probesize', str(max_bytes), '-analyzeduration', '5000000',
              '-f', 'mov', '-enable_drefs', '0', '-use_absolute_path', '0', '-i', 'pipe:0']
    try:
        data = await prepare_mp4_async(data)
        result = await _process(probe, [*common, '-show_entries',
            'stream=codec_type,codec_name,channels,sample_rate:format=duration', '-of', 'json'], data,
            maximum=8192, video_limits=True)
        metadata = json.loads(result)
        streams = metadata['streams']
        require(type(streams) is list and 1 < len(streams) <= 3, 'invalid_video_note')
        audio = [item for item in streams if item['codec_type'] == 'audio']
        video = [item for item in streams if item['codec_type'] == 'video']
        require(len(audio) == 1 and len(video) == 1 and len(streams) == 2, 'invalid_video_note')
        require(audio[0]['codec_name'] in {'aac', 'opus', 'mp3', 'pcm_s16le'}
                and audio[0]['channels'] in (1, 2)
                and 8000 <= int(audio[0]['sample_rate']) <= 96000, 'invalid_video_note')
        duration = metadata.get('format', {}).get('duration')
        if duration is not None:
            require(math.isfinite(float(duration)) and 0 < float(duration) <= max_seconds,
                    'voice_duration_limit')
        pcm = await _process(decoder, ['-nostdin', '-threads', '1', *common, '-map', '0:a:0',
            '-vn', '-sn', '-dn', '-t', str(max_seconds + 1), '-ac', '1', '-ar', '16000',
            '-threads', '1', '-f', 's16le', 'pipe:1'], data,
            maximum=int((max_seconds + 1) * 16000 * 2), video_limits=True)
        seconds = len(pcm) / (16000 * 2)
        require(len(pcm) % 2 == 0 and 0 < seconds <= max_seconds, 'voice_duration_limit')
        output = io.BytesIO()
        with wave.open(output, 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(pcm)
        return output.getvalue(), VideoNoteAudio(seconds, seconds)
    except VoiceRejected:
        raise
    except Exception:
        raise VoiceRejected('video_note_decode_failed') from None
