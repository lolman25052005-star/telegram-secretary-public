"""Durable Claude admission in integer nano-dollars; never stores prompts or keys.

Prices checked against Anthropic's official pricing on 2026-11-08. Only standard,
global, token-only Messages requests are supported. The conservative reservation
uses the model's entire 1M input window, including worst-case cache writes: token
count estimates are not a monetary guarantee. Uncertain requests retain their hold.
"""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import os
import secrets
import sqlite3

NANO = 1_000_000_000
MAX_INPUT = 1_000_000
WEB_SEARCH_NANO = 10_000_000  # Anthropic bills $10 per 1,000 web searches.
MODELS = frozenset({'claude-haiku-5-5', 'claude-sonnet-5-5', 'claude-opus-5-5', 'claude-fable-5-1'})


def unlimited_text_budget(environ=None):
    env = os.environ if environ is None else environ
    return env.get('SECRETARY_UNLIMITED_TEXT_BUDGET') == '1'


class ClaudeBudgetError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _require(value, reason='claude_usage_invalid'):
    if not value:
        raise ClaudeBudgetError(reason)


def _integer(value, maximum=2_000_000):
    _require(type(value) is int and 0 <= value <= maximum)
    return value


def rates(model, input_tokens):
    """Integer nano-USD/token: ordinary input, hit, 5m write, 1h write, output."""
    _require(model in MODELS, 'claude_price_unknown')
    if model == 'claude-sonnet-5-5':
        return 2000, 100, 2500, 4000, 10000
    if model == 'claude-opus-5-5':
        return 4000, 200, 5000, 8000, 20000
    if model == 'claude-fable-5-1':
        return 10000, 250, 12500, 20000, 50000
    return (100, 10, 125, 200, 500) if input_tokens <= 100_000 else (500, 50, 625, 1000, 2500)


@dataclass(frozen=True)
class ClaudeUsage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_5m_tokens: int
    cache_write_1h_tokens: int
    cost_nano: int


def parse_usage(model, usage, *, web_search_limit=0):
    _integer(web_search_limit, 1)
    _require(type(usage) is dict)
    ordinary = _integer(usage.get('input_tokens'))
    output = _integer(usage.get('output_tokens'))
    read = _integer(usage.get('cache_read_input_tokens', 0))
    created = _integer(usage.get('cache_creation_input_tokens', 0))
    detail = usage.get('cache_creation')
    if detail is None:
        # Cache writes must state their TTL; guessing 5m could undercount 1h.
        _require(created == 0)
        short = long = 0
    else:
        _require(type(detail) is dict)
        short = _integer(detail.get('ephemeral_5m_input_tokens', 0))
        long = _integer(detail.get('ephemeral_1h_input_tokens', 0))
        _require(short + long == created)
    total = ordinary + read + created
    _require(0 < total <= MAX_INPUT)
    _require(usage.get('service_tier', 'standard') == 'standard')
    _require(usage.get('inference_geo', 'global') == 'global')
    _require(usage.get('speed', 'standard') in (None, 'standard'))
    tools = usage.get('server_tool_use')
    if tools is None:
        tools = {}
    _require(type(tools) is dict and all(type(v) is int and
             0 <= v <= (web_search_limit if k == 'web_search_requests' else 0)
             for k, v in tools.items()),
             'claude_unpriced_tools')
    base, hit, write5, write1, out = rates(model, total)
    cost = ordinary * base + read * hit + short * write5 + long * write1 + output * out
    return ClaudeUsage(total, output, read, short, long, cost + WEB_SEARCH_NANO * tools.get('web_search_requests', 0))


def _money(environ, name, default):
    try:
        amount = Decimal(environ.get(name, default))
        _require(amount.is_finite() and 0 < amount <= 10_000, 'claude_budget_configuration')
        nano = amount * NANO
        _require(nano == nano.to_integral_value(), 'claude_budget_configuration')
        return int(nano)
    except (InvalidOperation, TypeError):
        raise ClaudeBudgetError('claude_budget_configuration') from None


class ClaudeBudget:
    def __init__(self, path=None, *, environ=None, now=None):
        if path is None:
            import storage
            path = storage.DB_PATH
        env = os.environ if environ is None else environ
        self.path = path
        self.unlimited = unlimited_text_budget(env)
        if not self.unlimited:
            self.base = _money(env, 'SECRETARY_CLAUDE_BASE_USD', '120')
            self.ceiling = _money(env, 'SECRETARY_CLAUDE_LIMIT_USD', '140')
            _require(self.base <= self.ceiling, 'claude_budget_configuration')
        self.now = now or (lambda: datetime.now(timezone.utc))

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.execute('''CREATE TABLE IF NOT EXISTS claude_budget_calls (
            id TEXT PRIMARY KEY, period TEXT NOT NULL, model TEXT NOT NULL,
            state TEXT NOT NULL, hold_nano INTEGER NOT NULL, cost_nano INTEGER,
            input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
            cache_write_5m_tokens INTEGER, cache_write_1h_tokens INTEGER)''')
        db.commit()
        return db

    def _period(self):
        return self.now().astimezone(timezone.utc).strftime('%Y-%m')

    @staticmethod
    def _totals(db, period):
        # Old uncertain requests never vanish at midnight/month rollover.
        paid = db.execute("SELECT coalesce(sum(cost_nano),0) FROM claude_budget_calls WHERE period=? AND state='settled'", (period,)).fetchone()[0]
        held = db.execute("SELECT coalesce(sum(hold_nano),0) FROM claude_budget_calls WHERE state IN ('held','uncertain')").fetchone()[0]
        return paid, held

    def reserve(self, model, max_output_tokens, *, cache_ttl='5m', web_search_limit=0):
        _integer(web_search_limit, 1)
        _require(type(max_output_tokens) is int and 1 <= max_output_tokens <= 8192,
                 'claude_output_limit')
        _require(cache_ttl in ('none', '5m', '1h'), 'claude_cache_configuration')
        base, _, write5, write1, output = rates(model, MAX_INPUT)
        input_rate = {'none': base, '5m': write5, '1h': write1}[cache_ttl]
        hold = MAX_INPUT * input_rate + max_output_tokens * output + web_search_limit * WEB_SEARCH_NANO
        try:
            with closing(self._connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                if not self.unlimited:
                    paid, held = self._totals(db, self._period())
                    _require(paid + held + hold <= self.ceiling, 'claude_monthly_limit')
                key = secrets.token_hex(16)
                db.execute("INSERT INTO claude_budget_calls(id,period,model,state,hold_nano) VALUES(?,?,?,'held',?)",
                           (key, self._period(), model, hold))
                return key
        except (sqlite3.Error, OSError):
            raise ClaudeBudgetError('claude_budget_unavailable') from None

    def uncertain(self, key):
        try:
            with closing(self._connect()) as db, db:
                db.execute("UPDATE claude_budget_calls SET state='uncertain' WHERE id=? AND state='held'", (key,))
        except (sqlite3.Error, OSError):
            pass  # The already durable hold remains, never release on an error.

    def settle(self, key, usage):
        _require(isinstance(usage, ClaudeUsage))
        try:
            with closing(self._connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT state,hold_nano FROM claude_budget_calls WHERE id=?', (key,)).fetchone()
                _require(row is not None, 'claude_budget_reservation_missing')
                if row[0] == 'settled':
                    return  # Idempotent completion cannot double charge.
                _require(usage.cost_nano <= row[1], 'claude_reservation_exceeded')
                db.execute("UPDATE claude_budget_calls SET state='settled',cost_nano=?,input_tokens=?,output_tokens=?,cache_read_tokens=?,cache_write_5m_tokens=?,cache_write_1h_tokens=? WHERE id=?",
                           (usage.cost_nano, usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
                            usage.cache_write_5m_tokens, usage.cache_write_1h_tokens, key))
        except (sqlite3.Error, OSError):
            raise ClaudeBudgetError('claude_budget_unavailable') from None

    def snapshot(self):
        try:
            with closing(self._connect()) as db:
                paid, held = self._totals(db, self._period())
                uncertain = db.execute("SELECT count(*) FROM claude_budget_calls WHERE state IN ('held','uncertain')").fetchone()[0]
            return {'provider': 'claude', 'period': self._period(), 'period_timezone': 'UTC',
                    'base_usd': None if self.unlimited else self.base / NANO,
                    'limit_usd': None if self.unlimited else self.ceiling / NANO,
                    'spent_usd': paid / NANO, 'reserved_usd': held / NANO,
                    'remaining_usd': None if self.unlimited else max(0, self.ceiling - paid - held) / NANO,
                    'reserve_in_use': not self.unlimited and paid + held >= self.base, 'hard_limit': not self.unlimited,
                    'unresolved_calls': uncertain, 'rates_date': '2026-11-08',
                    'provider_bill': False}
        except (sqlite3.Error, OSError):
            return {'provider': 'claude', 'unavailable': True, 'hard_limit': not self.unlimited}
