"""Run inside the runtime image with synthetic credentials and a disposable volume."""
import argparse
import os
from pathlib import Path
import sys
import subprocess
import asyncio
import tempfile
from types import SimpleNamespace

sys.path.insert(0, '/app')
from config import TELEGRAM_BOT_TOKEN, OPENAI_API_KEY
from scripts.provision_owner import provision_owner
from runtime_config import read_secret
from xai_runtime import grok_ready


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('phase', choices=['write', 'read'])
    args = parser.parse_args()
    assert os.getuid() == 10001 and os.getgid() == 10001
    assert TELEGRAM_BOT_TOKEN == '101:offline-placeholder'
    assert OPENAI_API_KEY == 'offline-placeholder'
    assert read_secret('OPENAI_API_KEY') == 'offline-placeholder'
    assert read_secret('XAI_API_KEY') == 'offline-placeholder'
    assert os.environ.get('SECRETARY_GROK_ENABLED') == '0'
    assert grok_ready() is False
    # The runtime must support the same decoder that passed offline format tests.
    for binary in ('/usr/bin/ffmpeg', '/usr/bin/ffprobe'):
        probe = subprocess.run([binary, '-version'], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        assert probe.returncode == 0 and b'version' in probe.stdout[:160]
    assert not Path('/app/.env').exists()
    # Exercise the runtime's actual COPY/ignore result, not the test image:
    # missing optional modules or an unusable FTS build must fail delivery.
    import academic_category
    from academic_collection import AcademicCollectionStore
    from academic_collector import private_directory
    from owner_academic import search_owner_messages
    with tempfile.TemporaryDirectory(prefix='academic-smoke-') as directory:
        academic = AcademicCollectionStore(Path(directory) / 'collection.sqlite',
            owner_id=101, owner_guard=lambda: True, private_guard=private_directory)
        source = -1001234567890
        academic.configure(source, title='Synthetic course', destination_id=101, enabled=True, after_id=0)
        academic.ingest(source, 1, sent_at='2026-10-13T09:00:00+00:00',
            text='Экзамен по биохимии в аудитории 405.', copy=False)
        rendered, _ = search_owner_messages(academic, 'Когда экзамен по биохимии?', (source,))
        assert '405' in rendered and '2026-10-13' in rendered
        assert academic.category_access() == {}
        academic.delete(source, 1, copy=False)
        assert search_owner_messages(academic, 'Когда экзамен по биохимии?', (source,))[0] == ''
    try:
        Path('/app/forbidden-write').touch()
    except OSError:
        pass
    else:
        raise AssertionError('Application filesystem must be read-only')
    data = Path('/app/data')
    if args.phase == 'write':
        assert not (data / 'persistent-marker').exists()
        (data / 'media').mkdir()
        (data / 'media' / 'sample').write_text('synthetic-media', encoding='utf-8')
        (data / 'persistent-marker').write_text('synthetic-state', encoding='utf-8')
        provision_owner(101, data / 'smoke.db')
    else:
        assert (data / 'persistent-marker').read_text(encoding='utf-8') == 'synthetic-state'
        assert (data / 'media' / 'sample').read_text(encoding='utf-8') == 'synthetic-media'
        provision_owner(101, data / 'smoke.db')
    from abuse_limits import initialize_runtime_limits, RequestScope, AbuseRejected
    limits = initialize_runtime_limits(data / 'smoke.db')
    scope = RequestScope(101, 'synthetic', 102, 'persistent-budget')
    if args.phase == 'write':
        limits.begin_video(scope, 'synthetic-video')
    else:
        try:
            limits.begin_video(scope, 'synthetic-video')
        except AbuseRejected as exc:
            assert exc.reason == 'abuse_duplicate'
        else:
            raise AssertionError('Restart must not reset video admission')
    import storage
    from runtime_health import QueueHealth, record_component_health, record_successful_poll, runtime_is_healthy
    storage.DB_PATH = data / 'smoke.db'
    app = SimpleNamespace(bot_data={'miniapp_status': 'disabled'})
    asyncio.run(record_component_health(app, QueueHealth()))
    record_successful_poll()
    assert runtime_is_healthy(), 'SQLite commit/component health must work in the restricted image'
    os.environ['SECRETARY_MINIAPP_ENABLED'] = '1'
    app.bot_data['miniapp_status'] = 'unavailable'
    asyncio.run(record_component_health(app, QueueHealth()))
    assert not runtime_is_healthy(), 'Successful polling must not hide Mini App startup failure'
    print('Container checks passed: non-root, mounted credentials, read-only code, persistent data, component health.')


if __name__ == '__main__':
    main()
