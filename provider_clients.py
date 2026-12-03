"""Opt-in text routing; the original SDK still handles ASR and visual/video work.

Application callers keep their existing authorization, schemas and request
deadlines. An error on Claude never silently consumes an OpenAI allowance.
"""
from types import SimpleNamespace
import os
import openai
from claude_provider import ClaudeHTTP, provider_name, text_model

EFFORT_LEVELS = ('low', 'medium', 'high', 'xhigh', 'max')
PREMIUM_DEFAULT_EFFORT = {'claude-opus-5-5': 'medium', 'claude-fable-5-1': 'high'}


def available_reply_models():
    if provider_name() != 'claude':
        return {}
    return {'luna': text_model('gpt-5.6-luna'), 'sol': text_model('gpt-5.6-sol')}


def stored_reply_effort():
    import storage
    value = storage.get_setting('reply_reasoning_effort') or 'auto'
    if value not in ('auto', *EFFORT_LEVELS):
        raise ValueError('Invalid saved reply reasoning effort.')
    return value


def reply_timeout(fallback):
    """An explicit operator value leaves room for Fable reasoning, still bounded
    by the owner Mini App's outer HTTP deadline. No effect on the media route."""
    value = os.environ.get('SECRETARY_CLAUDE_REPLY_TIMEOUT_SECONDS')
    if value is None or not uses_claude({'input': ''}):
        return fallback
    if len(value) > 2 or not value.isascii() or not value.isdigit() or not 5 <= int(value) <= 85:
        raise ValueError('Invalid Claude reply timeout.')
    return int(value)


def reply_options(model, max_output_tokens, *, effort=None):
    """Used only for peer/owner replies; keep the video route and tasks independent."""
    options = {'max_output_tokens': max_output_tokens}
    if uses_claude({'input': ''}):
        default = PREMIUM_DEFAULT_EFFORT.get(text_model(model))
        if default:
            preference = stored_reply_effort()
            effort = default if preference == 'auto' else preference
            # Private adaptive thinking and the visible answer share max_tokens.
            floor = {'low': 1024, 'medium': 2048, 'high': 4096, 'xhigh': 8192, 'max': 8192}
            options['max_output_tokens'] = max(max_output_tokens, floor[effort])
    if effort is not None:
        options['reasoning'] = {'effort': effort}
    return options


def routes_differ(first, second):
    if uses_claude({'input': ''}):
        return text_model(first) != text_model(second)
    return first != second


def uses_claude(arguments):
    if provider_name() != 'claude':
        return False
    import abuse_limits
    if abuse_limits.has_video_budget():
        return False  # Preserve one existing OpenAI-priced video allowance.
    source = arguments.get('input')
    if isinstance(source, list):
        for message in source:
            if isinstance(message, dict) and isinstance(message.get('content'), list):
                if any(isinstance(block, dict) and block.get('type') in
                       ('input_image', 'input_audio', 'input_file') for block in message['content']):
                    return False
    return True


class _Responses:
    def __init__(self, owner):
        self.owner = owner
        self.input_tokens = SimpleNamespace(count=self.count)

    def count(self, **arguments):
        if not uses_claude(arguments):
            return self.owner._sdk.responses.input_tokens.count(**arguments)
        provider = ClaudeHTTP(timeout=self.owner._timeout)
        return provider.acount(**arguments) if self.owner._async else provider.count(**arguments)

    def create(self, **arguments):
        if not uses_claude(arguments):
            return self.owner._sdk.responses.create(**arguments)
        provider = ClaudeHTTP(timeout=self.owner._timeout)
        return provider.agenerate(**arguments) if self.owner._async else provider.generate(**arguments)

    def parse(self, **arguments):
        if not uses_claude(arguments):
            return self.owner._sdk.responses.parse(**arguments)
        provider = ClaudeHTTP(timeout=self.owner._timeout)
        return provider.agenerate(**arguments) if self.owner._async else provider.generate(**arguments)


class _Client:
    def __init__(self, sdk, *, asynchronous, timeout):
        self._sdk, self._async, self._timeout = sdk, asynchronous, timeout
        self.responses = _Responses(self)

    def with_options(self, **options):
        return _Client(self._sdk.with_options(**options), asynchronous=self._async,
                       timeout=options.get('timeout', self._timeout))

    def __getattr__(self, name):
        return getattr(self._sdk, name)


def OpenAI(**options):
    sdk = openai.OpenAI(**options)
    return _Client(sdk, asynchronous=False, timeout=options.get('timeout', 30))


def AsyncOpenAI(**options):
    sdk = openai.AsyncOpenAI(**options)
    return _Client(sdk, asynchronous=True, timeout=options.get('timeout', 30))
