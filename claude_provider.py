"""Bounded native Anthropic Messages adapter, using the existing pinned httpx.

No tools, redirects, retries, remote files or implicit fallback. The caller's
already-authorized input is preserved; this module adds no memory or permissions.
"""
from dataclasses import dataclass
import json
import os
from types import SimpleNamespace
import httpx
from pydantic import BaseModel
from claude_budget import ClaudeBudget, ClaudeBudgetError, MODELS, parse_usage
from runtime_config import read_secret

API_ROOT = 'https://api.anthropic.com/v1/'
API_VERSION = '2026-10-21'
MAX_WIRE_BYTES = 256_000
MAX_RESPONSE_BYTES = 1_048_576


class ClaudeUnavailable(ValueError):
    pass


def provider_name(environ=None):
    env = os.environ if environ is None else environ
    value = env.get('SECRETARY_TEXT_PROVIDER', 'openai')
    if value not in ('openai', 'claude'):
        raise ClaudeUnavailable('Invalid text provider configuration.')
    return value


def text_model(model, environ=None):
    env = os.environ if environ is None else environ
    if model in MODELS:
        return model
    setting = {'gpt-5.6-luna': 'SECRETARY_CLAUDE_DEFAULT_MODEL',
               'gpt-5.6-sol': 'SECRETARY_CLAUDE_COMPLEX_MODEL'}.get(model)
    if setting is None:
        raise ClaudeUnavailable('Unknown Claude model route.')
    result = env.get(setting, 'claude-sonnet-5-5')
    if result not in MODELS:
        raise ClaudeUnavailable('Unknown Claude model configuration.')
    return result


def _require(value):
    if not value:
        raise ClaudeUnavailable('Unsupported or invalid Claude response/request.')


def _safe_schema(value):
    """Simplify wire constraints; the original Pydantic type validates output."""
    if isinstance(value, list):
        return [_safe_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    removed = {'minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum',
               'multipleOf', 'minLength', 'maxLength', 'pattern', 'format',
               'maxItems', 'uniqueItems', 'default', 'title'}
    # In a named map, "title", "format" etc. can be application field names.
    # Only strip unsupported keywords from schemas, never from those maps.
    result = {}
    for key, item in value.items():
        if key in removed:
            continue
        if key in {"properties", "$defs", "definitions"} and isinstance(item, dict):
            result[key] = {name: _safe_schema(schema) for name, schema in item.items()}
        else:
            result[key] = _safe_schema(item)
    constraints = {key: item for key, item in value.items() if key in removed - {'default', 'title'}}
    if constraints:
        result['description'] = (str(result.get('description', '')) + ' Constraints: ' +
                                 json.dumps(constraints, ensure_ascii=False)).strip()
    if result.get('minItems', 0) not in (0, 1):
        result.pop('minItems', None)
    if 'const' in result:
        result['enum'] = [result.pop('const')]
    if result.get('type') == 'object' or 'properties' in result:
        result['additionalProperties'] = False
    return result


def build_request(arguments, *, counting=False):
    allowed = {'model', 'instructions', 'input', 'text_format', 'text', 'max_output_tokens',
               'reasoning', 'tools', 'store', 'service_tier'}
    _require(not (set(arguments) - allowed))
    _require(arguments.get('tools', []) == [] and arguments.get('store', False) is False)
    _require(arguments.get('service_tier', 'default') == 'default')
    model = text_model(arguments.get('model'))
    instructions = arguments.get('instructions', '')
    _require(type(instructions) is str)
    system = [{'type': 'text', 'text': instructions}] if instructions else []
    source = arguments.get('input')
    if type(source) is str:
        source = [{'role': 'user', 'content': source}]
    _require(type(source) is list and 0 < len(source) <= 200)
    messages = []
    for entry in source:
        _require(type(entry) is dict and set(entry) <= {'role', 'content', 'type'})
        role, content = entry.get('role'), entry.get('content')
        _require(role in ('user', 'assistant', 'system', 'developer'))
        if type(content) is str:
            blocks = [{'type': 'text', 'text': content}]
        else:
            _require(type(content) is list and 0 < len(content) <= 64)
            blocks = []
            for block in content:
                _require(type(block) is dict and set(block) <= {'type', 'text'} and
                         block.get('type') in ('input_text', 'output_text', 'text') and type(block.get('text')) is str)
                blocks.append({'type': 'text', 'text': block['text']})
        _require(all(block['text'] for block in blocks))
        if role in ('system', 'developer'):
            # Preserve order: a system message after conversation is unsupported.
            _require(not messages)
            system.extend(blocks)
        else:
            messages.append({'role': role, 'content': blocks})
    _require(messages and messages[-1]['role'] == 'user')
    cache = os.environ.get('SECRETARY_CLAUDE_CACHE_TTL', '5m')
    _require(cache in ('none', '5m', '1h'))
    if system and cache != 'none':
        system[-1]['cache_control'] = {'type': 'ephemeral', 'ttl': cache}
    reasoning = arguments.get('reasoning') or {}
    effort = reasoning.get('effort', 'low')
    _require(effort in ('none', 'minimal', 'low', 'medium', 'high') or
             (effort in ('xhigh', 'max') and model in ('claude-opus-5-5', 'claude-fable-5-1')))
    output_config = {'effort': 'low' if effort in ('none', 'minimal') else effort}
    validator = arguments.get('text_format')
    if validator is not None:
        _require(isinstance(validator, type) and issubclass(validator, BaseModel))
        schema = validator.model_json_schema()
    elif 'text' in arguments:
        fmt = arguments['text'].get('format', {})
        _require(fmt.get('type') == 'json_schema' and type(fmt.get('schema')) is dict)
        schema = fmt['schema']
    else:
        schema = None
    if schema is not None:
        output_config['format'] = {'type': 'json_schema', 'schema': _safe_schema(schema)}
    wire = {'model': model, 'messages': messages, 'output_config': output_config}
    if system:
        wire['system'] = system
    if not counting:
        maximum = arguments.get('max_output_tokens')
        _require(type(maximum) is int and 1 <= maximum <= 8192)
        # Standard speed is the default. Some models reject the optional speed
        # field even when explicitly set to "standard".
        wire.update(max_tokens=maximum, stream=False, service_tier='standard_only',
                    inference_geo='global')
    _require(len(json.dumps(wire, ensure_ascii=False).encode('utf-8')) <= MAX_WIRE_BYTES)
    return wire, validator, cache if system else 'none'


@dataclass(frozen=True)
class ClaudeResult:
    model: str
    output_text: str
    output_parsed: object
    usage: object
    status: str = 'completed'
    provider: str = 'claude'


def parse_result(body, model, validator, budget, reservation):
    _require(type(body) is dict and body.get('type') == 'message' and body.get('role') == 'assistant')
    _require(body.get('model') == model)
    usage = parse_usage(model, body.get('usage'))
    # Usage is payable even for a refusal, malformed JSON or a truncated answer.
    budget.settle(reservation, usage)
    _require(body.get('stop_reason') == 'end_turn' and body.get('stop_details') in (None, {}))
    content = body.get('content')
    _require(type(content) is list and 0 < len(content) <= 64)
    texts = []
    for item in content:
        _require(type(item) is dict)
        if item.get('type') in ('thinking', 'redacted_thinking'):
            continue  # Private reasoning is never delivered or logged.
        _require(item.get('type') == 'text' and type(item.get('text')) is str)
        _require(not item.get('citations'))  # No citation/document tools were sent.
        texts.append(item['text'])
    text = ''.join(texts)
    _require(bool(text.strip()) and len(text.encode('utf-8')) <= MAX_RESPONSE_BYTES)
    parsed = None
    if validator is not None:
        try:
            parsed = validator.model_validate_json(text, strict=True)
        except Exception:
            raise ClaudeUnavailable('Claude structured output failed validation.') from None
    normalized = SimpleNamespace(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
        input_tokens_details=SimpleNamespace(cached_tokens=usage.cache_read_tokens),
        claude_cost_nano=usage.cost_nano)
    return ClaudeResult(model, text, parsed, normalized)


def _headers():
    # Only server configuration selects a workspace. There is no per-request,
    # conversation, model-output or UI override, and this never selects a new
    # budget ledger. Empty means a key already scoped to a single workspace.
    workspace = os.environ.get('ANTHROPIC_WORKSPACE_ID', '')
    if workspace and (not workspace.startswith('wrkspc_') or not 8 <= len(workspace) <= 128
            or not workspace[7:].isascii() or not workspace[7:].isalnum()):
        raise ClaudeUnavailable('Invalid Anthropic workspace configuration.')
    headers = {'Authorization': 'Bearer ' + read_secret('ANTHROPIC_API_KEY'),
               'anthropic-version': API_VERSION, 'Content-Type': 'application/json'}
    if workspace:
        headers['anthropic-workspace-id'] = workspace
    return headers


def _decoded(raw):
    try:
        return json.loads(raw)
    except Exception:
        raise ClaudeUnavailable('Claude returned invalid JSON.') from None


class ClaudeHTTP:
    def __init__(self, *, timeout=30, transport=None, async_transport=None, budget=None):
        self.timeout = timeout
        self.transport, self.async_transport = transport, async_transport
        self.budget = budget

    def _post(self, endpoint, wire, headers):
        with httpx.Client(timeout=self.timeout, follow_redirects=False, trust_env=False,
                          transport=self.transport) as client:
            with client.stream('POST', API_ROOT + endpoint, json=wire, headers=headers) as response:
                if response.status_code != 200:
                    raise ClaudeUnavailable('Claude request failed; no automatic retry.')
                result = bytearray()
                for block in response.iter_bytes():
                    result.extend(block)
                    _require(len(result) <= MAX_RESPONSE_BYTES)
                return _decoded(result)

    async def _apost(self, endpoint, wire, headers):
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False, trust_env=False,
                                     transport=self.async_transport) as client:
            async with client.stream('POST', API_ROOT + endpoint, json=wire, headers=headers) as response:
                if response.status_code != 200:
                    raise ClaudeUnavailable('Claude request failed; no automatic retry.')
                result = bytearray()
                async for block in response.aiter_bytes():
                    result.extend(block)
                    _require(len(result) <= MAX_RESPONSE_BYTES)
                return _decoded(result)

    def count(self, **arguments):
        wire, _, _ = build_request(arguments, counting=True)
        try:
            result = self._post('messages/count_tokens', wire, _headers())
            count = result.get('input_tokens')
            _require(type(count) is int and 0 < count < 1_000_000)
            return SimpleNamespace(input_tokens=count)
        except Exception:
            raise ClaudeUnavailable('Claude token count unavailable.') from None

    async def acount(self, **arguments):
        wire, _, _ = build_request(arguments, counting=True)
        try:
            result = await self._apost('messages/count_tokens', wire, _headers())
            count = result.get('input_tokens')
            _require(type(count) is int and 0 < count < 1_000_000)
            return SimpleNamespace(input_tokens=count)
        except Exception:
            raise ClaudeUnavailable('Claude token count unavailable.') from None

    def generate(self, **arguments):
        wire, validator, ttl = build_request(arguments)
        headers = _headers()  # Local configuration failure precedes reservation.
        budget = self.budget or ClaudeBudget()
        reservation = budget.reserve(wire['model'], wire['max_tokens'], cache_ttl=ttl)
        try:
            body = self._post('messages', wire, headers)
            return parse_result(body, wire['model'], validator, budget, reservation)
        except BaseException as error:
            budget.uncertain(reservation)
            if isinstance(error, ClaudeBudgetError) or not isinstance(error, Exception):
                raise
            raise ClaudeUnavailable('Claude request failed; reserved cost retained when uncertain.') from None

    async def agenerate(self, **arguments):
        wire, validator, ttl = build_request(arguments)
        headers = _headers()
        budget = self.budget or ClaudeBudget()
        reservation = budget.reserve(wire['model'], wire['max_tokens'], cache_ttl=ttl)
        try:
            body = await self._apost('messages', wire, headers)
            return parse_result(body, wire['model'], validator, budget, reservation)
        except BaseException as error:
            budget.uncertain(reservation)
            if isinstance(error, ClaudeBudgetError) or not isinstance(error, Exception):
                raise  # Preserve cancellation and shutdown semantics.
            raise ClaudeUnavailable('Claude request failed; reserved cost retained when uncertain.') from None
