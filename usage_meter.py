"""Daily provider token totals only: no user IDs, messages, keys or payloads."""
from contextlib import closing
from datetime import datetime, timezone, timedelta
import sqlite3
import secrets
from pathlib import Path
import storage
from claude_budget import MODELS as CLAUDE_MODELS

# Standard short-context published rates, checked 2026-10-07. Estimates, not bills.
RATES = {'gpt-5.6-luna': (.20, .02, 1.20), 'gpt-5.6-sol': (4., .40, 20.)}
MODELS = frozenset(RATES) | CLAUDE_MODELS | {'grok-4.20-0309-non-reasoning', 'gpt-4o-mini-transcribe-2025-12-15'}
KINDS = frozenset({'dialog','image','video','document','owner_task','mail','summary','transcription','grok'})


def _metrics_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS ai_call_metrics (
        call_id TEXT PRIMARY KEY, day TEXT NOT NULL, model TEXT NOT NULL, kind TEXT NOT NULL,
        state TEXT NOT NULL, usage_known INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0)''')
    db.execute('CREATE TABLE IF NOT EXISTS ai_call_scope(call_id TEXT PRIMARY KEY, area TEXT NOT NULL)')


def _counts(usage):
    incoming = getattr(usage, 'input_tokens', None)
    outgoing = getattr(usage, 'output_tokens', None)
    cached = getattr(getattr(usage, 'input_tokens_details', None), 'cached_tokens', 0)
    if not all(type(v) is int and 0 <= v <= 2_000_000 for v in (incoming, outgoing, cached)) or cached > incoming:
        return None
    return incoming, cached, outgoing


def _begin(model, kind):
    if model not in MODELS or kind not in KINDS:
        return None
    key = secrets.token_hex(16)
    now = datetime.now(timezone.utc)
    try:
        with closing(sqlite3.connect(storage.DB_PATH, timeout=.25)) as db, db:
            _metrics_schema(db)
            db.execute("INSERT INTO ai_call_metrics(call_id,day,model,kind,state) VALUES(?,?,?,?,'started')",
                       (key, now.date().isoformat(), model, kind))
            from abuse_limits import accounting_scope
            db.execute('INSERT INTO ai_call_scope VALUES(?,?)', (key, accounting_scope()))
            db.execute('DELETE FROM ai_call_metrics WHERE day<?', ((now-timedelta(days=90)).date().isoformat(),))
            db.execute('DELETE FROM ai_call_scope WHERE call_id NOT IN (SELECT call_id FROM ai_call_metrics)')
        return key
    except (sqlite3.Error, OSError):
        return None


def _complete(key, state, usage=None):
    if key is None:
        return
    counts = _counts(usage)
    try:
        with closing(sqlite3.connect(storage.DB_PATH, timeout=.25)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT day,model,kind FROM ai_call_metrics WHERE call_id=? AND state='started'", (key,)).fetchone()
            if row is None:
                return  # Repeated completion never increases totals.
            db.execute("UPDATE ai_call_metrics SET state=?,usage_known=?,input_tokens=?,cached_tokens=?,output_tokens=? WHERE call_id=? AND state='started'",
                       (state,int(counts is not None),*(counts or (0,0,0)),key))
            _schema(db)
            # Both views retain the same window. A completed call belongs to
            # its admission day even if the provider crosses UTC midnight.
            db.execute('DELETE FROM ai_usage_daily WHERE day<?',
                       ((datetime.now(timezone.utc)-timedelta(days=90)).date().isoformat(),))
            if counts is not None:
                db.execute('''INSERT INTO ai_usage_daily VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(day,model,kind) DO UPDATE SET calls=calls+1,
                    input_tokens=input_tokens+excluded.input_tokens,
                    cached_tokens=cached_tokens+excluded.cached_tokens,
                    output_tokens=output_tokens+excluded.output_tokens''',
                    (row[0],row[1],row[2],1,*counts))
    except (sqlite3.Error, OSError):
        pass


async def measured_async(factory, *, model, kind):
    """Record one actual provider invocation; no payloads, IDs, retry or credential changes.

    Unknown usage after transport failure or cancellation is not represented as a
    free request. Exceptions retain their original type for the existing policy.
    A process crash leaves `started`, explicitly reported as unresolved.
    """
    key = _begin(_metered_model(model, kind), kind)
    try:
        result = await factory()
    except BaseException:
        _complete(key, 'error_or_uncertain')
        raise
    _complete(key, 'returned', getattr(result, 'usage', None))
    return result


def measured_sync(factory, *, model, kind):
    key = _begin(_metered_model(model, kind), kind)
    try:
        result = factory()
    except BaseException:
        _complete(key, 'error_or_uncertain')
        raise
    _complete(key, 'returned', getattr(result, 'usage', None))
    return result


def _metered_model(model, kind):
    if kind not in {'image', 'video', 'transcription', 'grok'}:
        from provider_clients import uses_claude
        if uses_claude({'input': ''}):
            from claude_provider import text_model
            return text_model(model)
    return model


def claude_budget_summary():
    """Owner-only: exact local Claude ledger; does not query the provider bill."""
    from claude_budget import ClaudeBudget, ClaudeBudgetError
    try:
        return ClaudeBudget().snapshot()
    except ClaudeBudgetError:
        return {'provider': 'claude', 'unavailable': True, 'hard_limit': True}


def call_summary():
    """Owner-only totals; unknown prices/usage remain visible, never estimated as zero."""
    try:
        with closing(sqlite3.connect(Path(storage.DB_PATH).resolve().as_uri()+'?mode=ro',uri=True,timeout=.25)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ai_call_metrics'").fetchone():
                return {'calls':0,'kinds':[], 'provider_bill':False}
            rows=db.execute('SELECT model,kind,state,count(*),sum(usage_known),sum(input_tokens),sum(cached_tokens),sum(output_tokens) FROM ai_call_metrics GROUP BY model,kind,state').fetchall()
        return {'calls':sum(r[3] for r in rows), 'provider_bill':False,
                'kinds':[dict(model=r[0],kind=r[1],state=r[2],calls=r[3],usage_known=r[4],
                              input_tokens=r[5],cached_tokens=r[6],output_tokens=r[7],
                              price_known=r[0] in RATES or r[0] in CLAUDE_MODELS,
                              cost_source='claude_budget_ledger' if r[0] in CLAUDE_MODELS else 'daily_estimate') for r in rows],
                'note':'Транспортная ошибка или прерывание не подтверждают отсутствие списания. Коллектор, поиск и локальная адаптация не вызывают модель.'}
    except (sqlite3.Error,OSError):
        return {'unavailable':True}


def _schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS ai_usage_daily (
        day TEXT NOT NULL, model TEXT NOT NULL, kind TEXT NOT NULL,
        calls INTEGER NOT NULL, input_tokens INTEGER NOT NULL,
        cached_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
        PRIMARY KEY(day,model,kind))''')


def record_usage(model, usage, *, kind='dialog'):
    """Best effort accounting must never discard a completed reply."""
    if model not in MODELS or kind not in KINDS or usage is None:
        return
    incoming = getattr(usage, 'input_tokens', None)
    outgoing = getattr(usage, 'output_tokens', None)
    cached = getattr(getattr(usage, 'input_tokens_details', None), 'cached_tokens', 0)
    if not all(type(v) is int and 0 <= v <= 2_000_000 for v in (incoming, outgoing, cached)) or cached > incoming:
        return
    now = datetime.now(timezone.utc)
    try:
        with closing(sqlite3.connect(storage.DB_PATH, timeout=.25)) as db, db:
            _schema(db)
            db.execute('''INSERT INTO ai_usage_daily VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(day,model,kind) DO UPDATE SET calls=calls+1,
                input_tokens=input_tokens+excluded.input_tokens,
                cached_tokens=cached_tokens+excluded.cached_tokens,
                output_tokens=output_tokens+excluded.output_tokens''',
                (now.date().isoformat(), model, kind, 1, incoming, cached, outgoing))
            db.execute('DELETE FROM ai_usage_daily WHERE day<?', ((now-timedelta(days=90)).date().isoformat(),))
    except (sqlite3.Error, OSError):
        pass


def usage_summary():
    """Call only through an authenticated owner boundary."""
    try:
        with closing(sqlite3.connect(Path(storage.DB_PATH).resolve().as_uri()+'?mode=ro', uri=True, timeout=.25)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ai_usage_daily'").fetchone():
                return {'calls': 0, 'estimated_usd': 0, 'since': None, 'rates_date': '2026-10-07',
                        'estimate_scope': 'openai_only', 'claude_budget': claude_budget_summary()}
            rows = db.execute('SELECT day,model,calls,input_tokens,cached_tokens,output_tokens FROM ai_usage_daily').fetchall()
        amount = 0
        for _, model, _, incoming, cached, outgoing in rows:
            if model in RATES:
                inp, cache, out = RATES[model]
                amount += ((incoming-cached)*inp + cached*cache + outgoing*out)/1_000_000
        return {'calls':sum(r[2] for r in rows), 'estimated_usd':round(amount, 6),
                'since':min((r[0] for r in rows), default=None), 'rates_date':'2026-10-07',
                'business_alert':business_spending_alert(), 'estimate_scope':'openai_only',
                'claude_budget':claude_budget_summary()}
    except (sqlite3.Error, OSError):
        return {'unavailable':True}


def business_spending_alert():
    """Non-blocking owner notice only; pending explicit approval of a hard limit.

    Historical aggregates cannot distinguish an owner's media from peer media.
    Only new explicitly Business-scoped calls count; unknown costs stay visible.
    """
    result = {'threshold_usd':1.0, 'hard_limit':False, 'today_estimated_usd':0.0,
              'exceeded':False, 'unknown_usage_calls':0, 'price_unknown':False,
              'new_scoped_calls_only':True, 'rates_date':'2026-10-07',
              'provider':'openai', 'excludes_claude':True}
    try:
        with closing(sqlite3.connect(Path(storage.DB_PATH).resolve().as_uri()+'?mode=ro',uri=True,timeout=.25)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ai_call_scope'").fetchone():
                return result
            rows = db.execute('''SELECT m.model,m.usage_known,m.input_tokens,m.cached_tokens,m.output_tokens
                FROM ai_call_metrics m JOIN ai_call_scope s ON s.call_id=m.call_id
                WHERE m.day=? AND s.area='business' ''', (datetime.now(timezone.utc).date().isoformat(),)).fetchall()
        amount = 0.0
        for model, known, incoming, cached, outgoing in rows:
            if model in CLAUDE_MODELS:
                continue  # Its exact monthly cost/cache writes live in the separate ledger.
            result['unknown_usage_calls'] += int(not known)
            if model not in RATES:
                result['price_unknown'] = True
            elif known:
                inp, cache, out = RATES[model]
                amount += ((incoming-cached)*inp + cached*cache + outgoing*out)/1_000_000
        result['today_estimated_usd'] = round(amount,6)
        result['exceeded'] = amount >= result['threshold_usd']
        return result
    except (sqlite3.Error,OSError):
        return {**result,'unavailable':True}
