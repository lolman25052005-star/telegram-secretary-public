"""One process-wide admission slot for both frame and audio video decoding."""
import asyncio

DECODER_SLOT = asyncio.Semaphore(1)
