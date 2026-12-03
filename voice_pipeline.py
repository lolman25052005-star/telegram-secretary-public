"""Injected, bounded voice processing; importing this module performs no I/O.

Call only after a durable event claim and trusted Business connection check.
The guard must use current conversation cancellation/owner/policy state. This
module does not reply to Telegram or bypass the shared text-message policy.
"""
from usage_meter import measured_async, measured_sync
import asyncio
from dataclasses import dataclass
import math
import os
import re

from audio_validation import VoiceRejected, normalize_telegram_ogg_opus, require
from abuse_limits import AbuseRejected, admit_provider, reserve_asr


TRANSCRIBE_MODEL = "gpt-4o-mini-transcribe-2025-12-15"


@dataclass(frozen=True)
class VoiceDescriptor:
    business_connection_id: str
    chat_id: int
    message_id: int
    file_id: str
    file_unique_id: str
    declared_bytes: int
    declared_seconds: float
    mime_type: str | None = None
    source: str = 'voice'


@dataclass(frozen=True)
class VoicePolicy:
    enabled: bool = False
    max_bytes: int = 8 * 1024 * 1024
    max_seconds: float = 180
    max_transcript_chars: int = 12000
    max_in_flight: int = 1
    download_timeout_seconds: float = 20
    transcribe_timeout_seconds: float = 30
    max_pending: int = 4
    daily_seconds: int = 600

    @classmethod
    def from_environment(cls):
        enabled = os.getenv("SECRETARY_VOICE_ENABLED", "0")
        seconds = os.getenv("SECRETARY_VOICE_DAILY_SECONDS", "600")
        require(enabled in {"0", "1"} and re.fullmatch(r"[0-9]{1,4}", seconds) is not None,
                "invalid_voice_configuration")
        return cls(enabled=enabled == "1", daily_seconds=int(seconds))

    def __post_init__(self):
        require(type(self.enabled) is bool, "invalid_voice_configuration")
        require(type(self.max_bytes) is int and 1024 <= self.max_bytes <= 20_000_000,
                "invalid_voice_configuration")
        require(type(self.max_transcript_chars) is int and 1 <= self.max_transcript_chars <= 32000,
                "invalid_voice_configuration")
        require(type(self.max_in_flight) is int and 1 <= self.max_in_flight <= 2,
                "invalid_voice_configuration")
        require(type(self.max_pending) is int and 1 <= self.max_pending <= 8
                and type(self.daily_seconds) is int and 1 <= self.daily_seconds <= 3600,
                "invalid_voice_configuration")
        for value, maximum in ((self.max_seconds, 600), (self.download_timeout_seconds, 60),
                               (self.transcribe_timeout_seconds, 120)):
            require(type(value) in (int, float) and math.isfinite(value) and 0 < value <= maximum,
                    "invalid_voice_configuration")


@dataclass(frozen=True)
class VoiceTranscript:
    text: str
    duration_seconds: float
    business_connection_id: str
    chat_id: int
    message_id: int


def validate_descriptor(voice, policy):
    require(policy.enabled, "voice_disabled")
    require(isinstance(voice.business_connection_id, str) and bool(voice.business_connection_id)
            and type(voice.chat_id) is int and voice.chat_id > 0
            and type(voice.message_id) is int and voice.message_id > 0,
            "invalid_voice_identity")
    require(all(isinstance(value, str) and 0 < len(value) <= 512
                for value in (voice.file_id, voice.file_unique_id)), "invalid_voice_file_identity")
    require(type(voice.declared_bytes) is int and 0 < voice.declared_bytes <= policy.max_bytes,
            "voice_size_limit")
    require(type(voice.declared_seconds) in (int, float) and math.isfinite(voice.declared_seconds)
            and 0 < voice.declared_seconds <= policy.max_seconds, "voice_duration_limit")
    require(voice.source in ('voice', 'video_note', 'video'), 'unsupported_voice_format')
    accepted = ((None, 'video/mp4') if voice.source in ('video_note','video')
                else (None, "audio/ogg", "audio/opus", "application/ogg"))
    require(voice.mime_type in accepted,
            "unsupported_voice_format")


class OpenAITranscription:
    """Adapter over an already configured AsyncOpenAI client; no key loading."""
    def __init__(self, client, *, timeout_seconds=30):
        require(type(timeout_seconds) in (int, float) and math.isfinite(timeout_seconds)
                and 0 < timeout_seconds <= 120, "invalid_voice_configuration")
        self.client = client.with_options(timeout=timeout_seconds, max_retries=0)

    async def __call__(self, data, audio_info):
        try:
            import hashlib
            permit = admit_provider('transcription', TRANSCRIBE_MODEL, hashlib.sha256(data).hexdigest())
            reserve_asr(permit)
            result = await measured_async(lambda: self.client.audio.transcriptions.create(
                model=TRANSCRIBE_MODEL,
                file=(audio_info.filename, data, audio_info.content_type),
                response_format="json",
                include=["logprobs"],
            ), model=TRANSCRIBE_MODEL, kind='transcription')
        except AbuseRejected:
            raise
        except Exception:
            raise VoiceRejected("transcription_failed") from None
        require(isinstance(result.text, str), "invalid_or_oversized_transcript")
        require(any(char.isalnum() for char in result.text), "speech_unintelligible")
        # Ask for a repeat only when every scored lexical token is a poor guess.
        # Missing or malformed confidence metadata never vetoes nonempty speech.
        parts = getattr(result, 'logprobs', None)
        if not isinstance(parts, (list, tuple)):
            return result.text
        scores = []
        for part in parts:
            token = getattr(part, 'token', None)
            if not isinstance(token, str):
                return result.text
            if not any(char.isalnum() for char in token):
                continue
            score = getattr(part, 'logprob', None)
            if type(score) not in (int, float) or not math.isfinite(score) or score > 0:
                return result.text
            scores.append(score)
        if len(scores) >= 3 and max(scores) < math.log(0.1):
            raise VoiceRejected("speech_unintelligible")
        return result.text


class VoiceService:
    def __init__(self, *, download, transcribe, reserve_usage, policy=None):
        self.policy = policy or VoicePolicy()
        self.download = download
        self.transcribe = transcribe
        # Synchronous reservation callback from trusted application policy. It
        # records an attempt/duration BEFORE a billable call; no implicit budget.
        self.reserve_usage = reserve_usage
        self.slots = asyncio.Semaphore(self.policy.max_in_flight)

    async def process(self, voice, *, guard, authorize=None):
        validate_descriptor(voice, self.policy)
        require(guard("before_queue") is True, "voice_stale_or_forbidden")
        async with self.slots:
            require(guard("before_download") is True, "voice_stale_or_forbidden")
            try:
                async with asyncio.timeout(self.policy.download_timeout_seconds):
                    data = await self.download(voice, self.policy.max_bytes)
            except (VoiceRejected, AbuseRejected):
                raise
            except Exception:
                raise VoiceRejected("voice_download_failed") from None
            require(type(data) is bytes and len(data) == voice.declared_bytes, "voice_size_mismatch")
            if voice.source in ('video_note','video'):
                from video_note_audio import decode_video_note
                data, audio = await decode_video_note(data, max_bytes=self.policy.max_bytes,
                                                      max_seconds=self.policy.max_seconds)
            else:
                data, audio = await asyncio.to_thread(normalize_telegram_ogg_opus, data,
                    max_bytes=self.policy.max_bytes, max_seconds=self.policy.max_seconds)
            if authorize is not None:
                require(await authorize() is True, "voice_stale_or_forbidden")
            require(guard("before_transcription") is True, "voice_stale_or_forbidden")
            require(self.reserve_usage(voice, audio.encoded_seconds) is True, "voice_usage_denied")
            # Do not cancel this request merely because the owner starts typing.
            # Keep its slot until completion/timeout, then discard a stale result.
            # Cancellation at shutdown/timeout cannot promise zero provider cost.
            try:
                async with asyncio.timeout(self.policy.transcribe_timeout_seconds):
                    text = await self.transcribe(data, audio)
            except (VoiceRejected, AbuseRejected):
                raise
            except Exception:
                raise VoiceRejected("transcription_failed") from None
            require(guard("after_transcription") is True, "voice_stale_or_forbidden")
            require(isinstance(text, str) and 0 < len(text.strip()) <= self.policy.max_transcript_chars,
                    "invalid_or_oversized_transcript")
            return VoiceTranscript(text.strip(), audio.duration_seconds,
                                   voice.business_connection_id, voice.chat_id, voice.message_id)
