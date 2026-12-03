"""Explicit xAI-only structured dialogue calls; no config import or startup I/O."""
from usage_meter import measured_async, measured_sync
import asyncio
import math
import os

from openai import AsyncOpenAI, APITimeoutError, DefaultAsyncHttpxClient

from runtime_config import read_secret
from abuse_limits import AbuseRejected, admit_provider


XAI_ENDPOINT = "https://api.x.ai/v1"
XAI_MODEL = "grok-4.20-0309-non-reasoning"
MAX_OUTPUT_TOKENS = 1024
MAX_TOTAL_SECONDS = 30.0
NOT_READY = "Настоящий Grok не подключён: доступ xAI выключен или ключ недоступен."
REQUEST_FAILED = "Grok request failed; no automatic retry."
REQUEST_TIMED_OUT = "Grok request timed out; no automatic retry."
_client = None


class GrokUnavailableError(RuntimeError):
    """Only fixed text, never a provider error, key, URL or user's content."""


def _credential():
    try:
        if os.getenv("SECRETARY_GROK_ENABLED", "0") != "1":
            raise ValueError
        return read_secret("XAI_API_KEY")
    except Exception:
        raise GrokUnavailableError(NOT_READY) from None


def grok_ready():
    """Local availability only; no client creation, provider request or logging."""
    try:
        _credential()
        return True
    except Exception:
        return False


async def analyze_grok(*, payload, instructions, text_format, limits):
    """One xAI request. Input/provider choice are already authorized by caller.

    The deadline includes credential read, setup, HTTP and SDK parsing. It is
    cooperative; cancellation cannot guarantee provider billing stopped. This
    path never falls back to OpenAI or runs another request to repair output.
    """
    global _client
    loop = asyncio.get_running_loop()
    try:
        seconds = limits.total_timeout_seconds
        tokens = limits.max_output_tokens
        transport_seconds = limits.timeout_seconds
        if (type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0
                or type(tokens) is not int or tokens <= 0
                or type(transport_seconds) not in (int, float)
                or not math.isfinite(transport_seconds) or transport_seconds <= 0
                or not isinstance(payload, str) or not payload
                or not isinstance(instructions, str) or not instructions):
            raise GrokUnavailableError(REQUEST_FAILED)
        deadline = loop.time() + min(seconds, MAX_TOTAL_SECONDS)
        async with asyncio.timeout_at(deadline):
            key = _credential()
            if _client is None:
                _client = AsyncOpenAI(
                    api_key=key, base_url=XAI_ENDPOINT, organization="", project="",
                    timeout=min(transport_seconds, MAX_TOTAL_SECONDS), max_retries=0,
                    http_client=DefaultAsyncHttpxClient(follow_redirects=False, trust_env=False),
                )
            # Never let an old cached credential bypass a removed/disabled key.
            key = _credential()
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            admit_provider('grok', XAI_MODEL, instructions + payload)
            response = await measured_async(lambda: _client.with_options(
                api_key=key, base_url=XAI_ENDPOINT,
                timeout=min(transport_seconds, remaining), max_retries=0,
            ).responses.parse(
                model=XAI_MODEL, instructions=instructions, input=payload,
                text_format=text_format, max_output_tokens=min(tokens, MAX_OUTPUT_TOKENS),
                store=False,
            ), model=XAI_MODEL, kind='grok')
            if loop.time() >= deadline:
                raise TimeoutError
            if _credential() != key:
                raise GrokUnavailableError(NOT_READY)
            return response
    except (TimeoutError, APITimeoutError):
        raise GrokUnavailableError(REQUEST_TIMED_OUT) from None
    except (GrokUnavailableError, AbuseRejected):
        raise
    except Exception:
        raise GrokUnavailableError(REQUEST_FAILED) from None


async def close_grok_client():
    """Call after all Business requests have drained; never restart on close."""
    global _client
    client_to_close, _client = _client, None
    if client_to_close is not None:
        try:
            async with asyncio.timeout(5):
                await client_to_close.close()
        except Exception:
            raise GrokUnavailableError("Grok client cleanup failed.") from None
