"""Local health: polling, a committed DB write, queue progress and Mini App readiness.

No provider calls, credentials, dialogue text or IDs enter health markers.
The separate HTTPS probe checks Caddy/TLS; this module cannot prove external delivery.
"""
import argparse
import asyncio
from contextlib import closing
import json
import logging
import math
import os
from pathlib import Path
import time
import sqlite3

from telegram.ext import ExtBot


LOGGER = logging.getLogger(__name__)
DEFAULT_MAX_AGE = 120.0


def health_path():
    value = os.getenv("SECRETARY_HEALTH_FILE")
    return Path(value) if value else None


def reset_health():
    """Remove an earlier marker before the application initializes or polls."""
    path = health_path()
    if path is not None:
        path.unlink(missing_ok=True)
        path.with_suffix('.components').unlink(missing_ok=True)


def _write_marker(path, values):
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    try:
        temporary.write_text(json.dumps(dict(monotonic=time.monotonic(), pid=os.getpid(), **values)),
                             encoding='utf-8')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def probe_database(path):
    """Verify an actual small committed write to the existing application database."""
    # mode=rw cannot accidentally create an empty DB if the configured path is wrong.
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=rw', uri=True, timeout=1)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS runtime_health_state '
                   '(singleton INTEGER PRIMARY KEY CHECK(singleton=1), checked_at REAL NOT NULL)')
        db.execute('INSERT INTO runtime_health_state VALUES (1, ?) '
                   'ON CONFLICT(singleton) DO UPDATE SET checked_at=excluded.checked_at', (time.time(),))
        db.commit()


class QueueHealth:
    """Observe bounded work without exposing message content or changing queue state."""
    def __init__(self):
        self.observations = {}

    def check(self, application, now):
        observations = {}
        healthy = True
        business = application.bot_data.get('business_runtime')
        if business is not None:
            for key, state in tuple(business.conversations.items()):
                if not state.pending:
                    continue
                # Honour the configured owner wait/burst instead of flagging that
                # intentional delay as a stuck queue. Only an overdue unchanged
                # batch is unhealthy after a further five-minute progress window.
                deadline = business._reply_deadline(state)
                fingerprint = (state.version, tuple(state.pending), id(state.worker))
                previous = self.observations.get(('business', key))
                since = previous[1] if previous and previous[0] == fingerprint else now
                observations[('business', key)] = (fingerprint, since)
                if now > max(deadline, since) + 300:
                    healthy = False
        owner = application.bot_data.get('owner_runtime')
        queue = getattr(owner, 'queue', None)
        if queue is not None and (queue.workers or queue.jobs.qsize() or queue.starting):
            progress = queue.health_progress_at
            previous = self.observations.get(('owner',))
            since = previous[1] if previous and previous[0] == progress else now
            observations[('owner',)] = (progress, since)
            bound = queue.policy.request_timeout + queue.policy.delivery_timeout + 60
            if now - since > bound:
                healthy = False
        summary = application.bot_data.get('summary_runtime')
        if summary is not None and summary.active and (summary.task is None or summary.task.done()):
            healthy = False
        self.observations = observations
        return healthy


async def record_component_health(application, observer):
    import storage
    values = {'database': False, 'queues': False,
              'miniapp': os.getenv('SECRETARY_MINIAPP_ENABLED', '0') != '1'
                         or application.bot_data.get('miniapp_status') == 'ready'}
    try:
        await asyncio.to_thread(probe_database, storage.DB_PATH)
        values['database'] = True
    except (sqlite3.Error, OSError, ValueError):
        pass
    try:
        values['queues'] = observer.check(application, time.monotonic())
    except Exception:
        pass  # Unknown queue state fails closed; never log private exceptions.
    path = health_path()
    if path is not None:
        _write_marker(path.with_suffix('.components'), values)


async def start_health_monitor(application):
    if health_path() is None or application.bot_data.get('health_monitor') is not None:
        return
    observer = QueueHealth()

    async def monitor():
        while True:
            try:
                await record_component_health(application, observer)
            except OSError:
                LOGGER.warning('Unable to update the component health marker.')
            await asyncio.sleep(30)

    application.bot_data['health_monitor'] = asyncio.create_task(monitor(), name='secretary-health')


async def stop_health_monitor(application):
    task = application.bot_data.pop('health_monitor', None)
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    reset_health()


def runtime_is_healthy(max_age=DEFAULT_MAX_AGE):
    if not polling_is_healthy(max_age):
        return False
    try:
        path = health_path()
        with path.with_suffix('.components').open(encoding='utf-8') as source:
            raw = source.read(1025)
        if len(raw) > 1024:
            return False
        marker = json.loads(raw)
        stamp = marker.get('monotonic')
        with path.open(encoding='utf-8') as source:
            poll = json.loads(source.read(1025))
        return (type(stamp) in (int, float) and math.isfinite(stamp)
                and 0 <= time.monotonic() - stamp <= max_age
                and type(marker.get('pid')) is int and marker['pid'] == poll['pid']
                and all(marker.get(field) is True for field in ('database', 'queues', 'miniapp')))
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return False


def record_successful_poll():
    path = health_path()
    if path is None:
        return
    # The operator creates the private writable directory, e.g. a tmpfs mount.
    # Do not silently create directories on a possibly unintended filesystem.
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(
            json.dumps({"monotonic": time.monotonic(), "pid": os.getpid()}),
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def polling_is_healthy(max_age=DEFAULT_MAX_AGE):
    """Read only a small local marker; never initialize clients or load .env."""
    if not isinstance(max_age, (int, float)) or not math.isfinite(max_age) or max_age <= 0:
        return False
    path = health_path()
    if path is None:
        return False
    try:
        with path.open("r", encoding="utf-8") as marker_file:
            raw = marker_file.read(1025)
        if len(raw) > 1024:
            return False
        marker = json.loads(raw)
        if not isinstance(marker, dict):
            return False
        stamp = marker.get("monotonic")
        pid = marker.get("pid")
        if type(stamp) not in (int, float) or not math.isfinite(stamp):
            return False
        if type(pid) is not int or pid <= 0:
            return False
        age = time.monotonic() - stamp
        if not 0 <= age <= max_age:
            return False
        # Linux container healthchecks can reject a dead main process early.
        # Windows os.kill(..., 0) is intentionally avoided: it is not POSIX kill.
        if os.name == "posix":
            os.kill(pid, 0)
        return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False


class HealthReportingBot(ExtBot):
    async def get_updates(self, *args, **kwargs):
        updates = await super().get_updates(*args, **kwargs)
        try:
            record_successful_poll()
        except OSError:
            # Return received updates even if local health storage failed.
            # The unchanged/missing marker still makes the healthcheck fail.
            LOGGER.warning("Unable to update the polling health marker.")
        return updates


def main():
    parser = argparse.ArgumentParser(description="Check local polling, DB, queues and Mini App health.")
    parser.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE)
    args = parser.parse_args()
    return 0 if runtime_is_healthy(args.max_age) else 1


if __name__ == "__main__":
    raise SystemExit(main())
