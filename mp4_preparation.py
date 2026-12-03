"""Prepare untrusted MP4 bytes in a fixed, bounded, cancellation-safe worker.

No configuration, credentials, files from the input, or network are consulted.
Only the trusted worker path and Python executable are used as process arguments.
"""
import asyncio
from pathlib import Path
import sys


MAX_BYTES = 8 * 1024 * 1024
PREPARATION_SECONDS = 5
WORKER_MEMORY_BYTES = 192 * 1024 * 1024
WORKER_CPU_SECONDS = 2


async def _run_worker(data):
    process = None
    # Shield creation so cancellation cannot lose an already-started child.
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, '-I', str(Path(__file__).resolve()), '--worker',
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, limit=8192))

    async def write():
        try:
            # Bound the transport's own pending write buffer as well as input.
            for start in range(0, len(data), 65536):
                process.stdin.write(data[start:start + 65536])
                await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()

    async def read(stream, maximum):
        chunks, size = [], 0
        while True:
            chunk = await stream.read(min(8192, maximum - size + 1))
            if not chunk:
                return b''.join(chunks)
            size += len(chunk)
            if size > maximum:
                raise ValueError('video_preparation_output_limit')
            chunks.append(chunk)

    try:
        # Deadline includes worker startup, all hostile preparation and pipes.
        async with asyncio.timeout(PREPARATION_SECONDS):
            process = await asyncio.shield(spawn)
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(write())
                output = tasks.create_task(read(process.stdout, MAX_BYTES))
                tasks.create_task(read(process.stderr, 1024))
                tasks.create_task(process.wait())
        if process.returncode or len(output.result()) != len(data):
            raise ValueError('video_preparation_failed')
        return output.result()
    finally:
        if process is None:
            # Creation itself may have completed as its shield was cancelled.
            # Recover the handle before allowing cancellation to escape.
            process = await asyncio.shield(spawn)
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        async def discard(stream):
            while await stream.read(8192):
                pass
        async with asyncio.timeout(2):
            # Cancelled bounded readers may have left a full pipe. Drain only
            # after killing the child, without retaining its remaining output.
            async with asyncio.TaskGroup() as cleanup:
                cleanup.create_task(discard(process.stdout))
                cleanup.create_task(discard(process.stderr))
                cleanup.create_task(process.wait())


async def prepare_mp4_async(data):
    from video_frames import VideoFramesRejected
    if type(data) is not bytes or not 0 < len(data) <= MAX_BYTES:
        raise VideoFramesRejected('video_size_limit')
    try:
        return await _run_worker(data)
    except asyncio.CancelledError:
        raise
    except Exception:
        # Child diagnostics and supplied bytes never become user-facing errors.
        raise VideoFramesRejected('video_preparation_failed') from None


def _worker():
    if sys.platform != 'win32':
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (WORKER_MEMORY_BYTES,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (WORKER_CPU_SECONDS,) * 2)
        resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # -I removes the script directory. Restore only this trusted source path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from video_frames import prepare_mp4
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    result = prepare_mp4(data)
    if len(result) != len(data) or len(result) > MAX_BYTES:
        raise ValueError('video_preparation_failed')
    sys.stdout.buffer.write(result)


if __name__ == '__main__':
    try:
        if sys.argv[1:] != ['--worker']:
            raise ValueError('video_preparation_worker_only')
        _worker()
    except Exception:
        sys.exit(2)
