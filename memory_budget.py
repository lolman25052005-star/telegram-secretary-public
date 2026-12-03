"""Build bounded peer context with its summary, references and contiguous history.

When monetary controls are enabled, check the relative envelope with the provider.
Video always retains its separate spending and input controls.
"""
import asyncio
import json
from dataclasses import replace
from dialog_request import (ContextBudgetUnavailable, MAX_CONTENT_CHARS, MAX_RECENT_HISTORY_CHARS,
                            RECENT_MESSAGE_LIMIT)
import abuse_limits
from claude_budget import unlimited_text_budget


MAX_INPUT_MULTIPLIER = 5
MAX_RECENT_MESSAGES = RECENT_MESSAGE_LIMIT


def _generation_count_wire(arguments):
    """Count the same input and schema sent to Responses, not a text estimate."""
    from openai.lib._parsing._responses import type_to_text_format_param
    wire = {key: arguments[key] for key in ('model', 'instructions', 'input', 'reasoning', 'tools')
            if key in arguments}
    if 'text_format' in arguments:
        wire['text'] = {'format': type_to_text_format_param(arguments['text_format'])}
    elif 'text' in arguments:
        wire['text'] = arguments['text']
    return wire


def _admit_count(wire, tag):
    abuse_limits.require_video_model(wire['model'])
    abuse_limits.admit_provider('token_count', wire['model'], fingerprint=tag + ':' + json.dumps(
        wire, ensure_ascii=False, sort_keys=True, separators=(',', ':')))


def _valid_count(response):
    value = getattr(response, 'input_tokens', None)
    if type(value) is not int or not 0 < value < 1000000:
        raise ValueError('Invalid token count.')
    return value


async def reserve_generation_cost(client, permit, arguments, *, seconds=4):
    """Video-scoped exact wire admission; non-video callers keep their workflow."""
    if not abuse_limits.has_video_budget():
        return
    wire = _generation_count_wire(arguments)
    _admit_count(wire, 'video-final-count')
    deadline = asyncio.get_running_loop().time() + seconds
    try:
        async with asyncio.timeout(seconds):
            response = await client.with_options(timeout=seconds, max_retries=0).responses.input_tokens.count(**wire)
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        tokens = _valid_count(response)
    except abuse_limits.AbuseRejected:
        raise
    except Exception:
        raise abuse_limits.AbuseRejected('video_cost_unavailable') from None
    abuse_limits.reserve_cost(permit, input_tokens=tokens, max_output_tokens=arguments['max_output_tokens'])


def reserve_generation_cost_sync(client, permit, arguments, *, seconds=4):
    """Legacy synchronous entry point uses the same monetary admission."""
    if not abuse_limits.has_video_budget():
        return
    wire = _generation_count_wire(arguments)
    _admit_count(wire, 'video-final-count')
    try:
        response = client.with_options(timeout=seconds, max_retries=0).responses.input_tokens.count(**wire)
        tokens = _valid_count(response)
    except abuse_limits.AbuseRejected:
        raise
    except Exception:
        raise abuse_limits.AbuseRejected('video_cost_unavailable') from None
    abuse_limits.reserve_cost(permit, input_tokens=tokens, max_output_tokens=arguments['max_output_tokens'])


def _candidates(request):
    if request.scoped_recent_history:
        # All three prices cover the same turns. If the full window exceeds a
        # configured spend limit, shorten long turns without dropping speakers.
        return list(dict.fromkeys(request.payload(recent_history_chars=budget)
                                  for budget in (MAX_RECENT_HISTORY_CHARS, 12_000, 2_400)))
    remaining = (MAX_CONTENT_CHARS - len(request.text)
                 - request.explicit_context_chars - len(request.summary))
    if remaining < 0:
        raise ContextBudgetUnavailable('content_limit')
    selected = []
    for item in reversed(request.history):
        role, text, voice = item
        if len(text) > remaining:
            # Never jump over a recent correction to retain older contradicted
            # material. At least the newest available record must fit whole.
            if not selected:
                raise ContextBudgetUnavailable('content_limit')
            break
        selected.append((role, text, voice))
        remaining -= len(text)
        if len(selected) == MAX_RECENT_MESSAGES:
            break
    selected.reverse()
    payloads = []
    # At most three contextual counts. Every candidate retains the full summary
    # and, when present, at least the newest message. There is no contextless
    # generation fallback for a request with remembered dialogue material.
    for size in dict.fromkeys((len(selected), (len(selected) + 1) // 2, min(1, len(selected)))):
        history = tuple(selected[-size:]) if size else ()
        try:
            payload = replace(request, history=history).payload()
        except (ValueError, ContextBudgetUnavailable):
            # JSON escaping can exhaust the independent serialized limit even
            # when character content fits. A smaller complete tail may fit.
            continue
        if payload not in payloads:
            payloads.append(payload)
    if not payloads:
        raise ContextBudgetUnavailable('content_limit')
    return payloads


async def choose_payload(request, instructions, client, text_format, *, seconds=4, baseline_instructions=None,
                         baseline_text_format=None, reasoning=None):
    """Admit one exactly counted payload, preserving summary and recent context."""
    from openai.lib._parsing._responses import type_to_text_format_param
    baseline = replace(request, summary='', history=(), initial=False,
                       general_context='', person_context='', privacy_facts=(),
                       stealth=False, custom_style='', personalization='', official_document='', document_sent=False,
                       academic_context='', academic_status='', recipient_name='', person_profile='', earlier_archive='').payload(
                           include_recipient_address=False)
    if not request.summary and not request.history and not request.has_context:
        return baseline, True
    # The richest complete, size-bounded tail is already first. Video keeps
    # exact-wire monetary admission through its own immutable per-file budget.
    if unlimited_text_budget() and not abuse_limits.has_video_budget():
        return (request.payload() if request.scoped_recent_history else _candidates(request)[0]), True
    payloads = _candidates(request)
    arguments = dict(model=request.model, instructions=instructions,
                     reasoning=reasoning or {'effort': 'none'}, text={'format': type_to_text_format_param(text_format)})

    async def count(payload, *, base=False):
        wire = dict(arguments)
        if base and baseline_instructions is not None:
            wire['instructions'] = baseline_instructions
        if base and baseline_text_format is not None:
            wire['text'] = {'format': type_to_text_format_param(baseline_text_format)}
        _admit_count({'input': payload, **wire}, 'memory-count')
        response = await client.with_options(timeout=seconds, max_retries=0).responses.input_tokens.count(
            input=payload, **wire)
        return _valid_count(response)

    tasks = [asyncio.create_task(count(baseline, base=True)),
             *(asyncio.create_task(count(payload)) for payload in payloads)]

    def verified(task):
        if not task.done() or task.cancelled():
            return None
        error = task.exception()
        if isinstance(error, abuse_limits.AbuseRejected):
            raise error
        if error is not None:
            return None
        return task.result()

    def check_admission_errors():
        # A permitted smaller count cannot turn another counter's durable
        # refusal into a generation fallback.
        for task in tasks:
            if task.done() and not task.cancelled() and isinstance(task.exception(), abuse_limits.AbuseRejected):
                raise task.exception()

    try:
        pending = set(tasks)
        deadline = asyncio.get_running_loop().time() + seconds
        while pending:
            timeout = deadline - asyncio.get_running_loop().time()
            if timeout <= 0:
                break
            _, pending = await asyncio.wait(pending, timeout=timeout,
                                            return_when=asyncio.FIRST_COMPLETED)
            check_admission_errors()
            bare = verified(tasks[0])
            if tasks[0].done() and bare is None:
                break  # The same-model baseline is indispensable.
            if bare is not None:
                for payload, task in zip(payloads, tasks[1:]):
                    if not task.done():
                        break  # Give the richer candidate its bounded chance.
                    tokens = verified(task)
                    if tokens is not None and tokens <= bare * MAX_INPUT_MULTIPLIER:
                        return payload, True
        check_admission_errors()
        bare = verified(tasks[0])
        if bare is not None:
            # A larger candidate timing out must not reject a smaller candidate
            # whose exact wire input has already been independently verified.
            for payload, task in zip(payloads, tasks[1:]):
                tokens = verified(task)
                if tokens is not None and tokens <= bare * MAX_INPUT_MULTIPLIER:
                    return payload, True
        unknown = bare is None or any(verified(task) is None for task in tasks[1:])
        raise ContextBudgetUnavailable('count_unavailable' if unknown else 'budget_exceeded') from None
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
