"""Canonical saved TTS PCM/WAV to bounded complete Ogg/Opus; pipes only."""
import asyncio
from dataclasses import dataclass
import io
import shutil
import wave

from audio_validation import inspect_ogg_opus,VoiceRejected
from speech_output import SpeechAudio,MAX_WAV_BYTES,MAX_SECONDS,pcm_audio
from speech_budget import SpeechError,require

MAX_OUTPUT=1024*1024
ENCODE_SECONDS=10
STARTUP_CLEANUP_SECONDS=2
ARGS=('-hide_banner','-loglevel','error','-nostdin','-protocol_whitelist','pipe',
      '-f','wav','-i','pipe:0','-map','0:a:0','-vn','-sn','-dn','-map_metadata','-1',
      '-ac','1','-ar','48000','-c:a','libopus','-application','voip','-b:a','32k',
      '-threads','1','-fflags','+bitexact','-flags:a','+bitexact','-f','opus','pipe:1')


@dataclass(frozen=True)
class EncodedVoice:
    data: bytes
    duration_seconds: float
    filename: str='assistant.ogg'
    content_type: str='audio/ogg'


def validate_audio(audio):
    require(isinstance(audio,SpeechAudio) and audio.synthetic is True and audio.content_type=='audio/wav'
        and type(audio.data) is bytes and 44<len(audio.data)<=MAX_WAV_BYTES,'speech_invalid_audio')
    try:
        with wave.open(io.BytesIO(audio.data),'rb') as stream:
            require((stream.getnchannels(),stream.getsampwidth(),stream.getframerate(),stream.getcomptype())==(1,2,24000,'NONE'),'speech_invalid_audio')
            canonical=pcm_audio(stream.readframes(stream.getnframes()))
        require(canonical.data==audio.data and canonical.duration_seconds==audio.duration_seconds,'speech_invalid_audio')
    except (EOFError,wave.Error,ValueError):raise SpeechError('speech_invalid_audio') from None
    return canonical


async def _encode(executable,data):
    process=None
    spawn=asyncio.create_task(asyncio.create_subprocess_exec(executable,*ARGS,
        stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,limit=8192))
    async def write():
        try:
            for start in range(0,len(data),65536):
                process.stdin.write(data[start:start+65536]);await process.stdin.drain()
        except (BrokenPipeError,ConnectionResetError):pass
        finally:process.stdin.close()
    async def read(stream,maximum):
        chunks=[];size=0
        while True:
            part=await stream.read(min(8192,maximum-size+1))
            if not part:return b''.join(chunks)
            size+=len(part);require(size<=maximum,'speech_invalid_audio');chunks.append(part)
    async def cleanup(child):
        child.stdin.close()
        if child.returncode is None:
            try:child.kill()
            except ProcessLookupError:pass
        async with asyncio.timeout(2):
            async def discard(stream):
                while await stream.read(8192):pass
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(discard(child.stdout));tasks.create_task(discard(child.stderr))
                tasks.create_task(child.wait())
    def late_cleanup(done):
        try:child=done.result()
        except BaseException:return
        # No process handle was available at the timeout. Kill as soon as
        # startup completes, even though the caller has already failed closed.
        if child.returncode is None:
            try:child.kill()
            except ProcessLookupError:pass
        task=asyncio.create_task(cleanup(child),name='secretary-voice-encoder-cleanup')
        def settled(result):
            try:result.result()
            except BaseException:pass
        task.add_done_callback(settled)
    try:
        async with asyncio.timeout(ENCODE_SECONDS):
            process=await asyncio.shield(spawn)
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(write());output=tasks.create_task(read(process.stdout,MAX_OUTPUT))
                tasks.create_task(read(process.stderr,4096));tasks.create_task(process.wait())
        require(process.returncode==0,'speech_invalid_audio')
        return output.result()
    except asyncio.CancelledError:raise
    except (OSError,TimeoutError,ExceptionGroup):raise SpeechError('speech_invalid_audio') from None
    finally:
        if process is None:
            try:
                async with asyncio.timeout(STARTUP_CLEANUP_SECONDS):process=await asyncio.shield(spawn)
            except TimeoutError:spawn.add_done_callback(late_cleanup)
            except OSError:process=None
        if process is not None:
            await cleanup(process)


async def encode_voice(audio):
    canonical=validate_audio(audio)
    executable=shutil.which('ffmpeg')
    require(executable is not None,'speech_invalid_audio')
    data=await _encode(executable,canonical.data)
    try:info=inspect_ogg_opus(data,max_bytes=MAX_OUTPUT,max_seconds=MAX_SECONDS)
    except VoiceRejected:raise SpeechError('speech_invalid_audio') from None
    # Opus padding/preskip cannot quietly drop the end of the saved answer.
    require(abs(info.duration_seconds-canonical.duration_seconds)<=1/24000,'speech_invalid_audio')
    return EncodedVoice(data,info.duration_seconds)
