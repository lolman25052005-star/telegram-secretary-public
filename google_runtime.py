"""Optional Google lifecycle. Imports do not load credentials or contact Google."""
import asyncio
import json
import os
import re
from pathlib import Path
import stat

from google_client import DRIVE_READONLY, GMAIL_SEND, GoogleClient, GoogleCredentials, REQUIRED_SCOPES
from google_state import GoogleState
from google_service import GoogleService
from owner_context import OwnerContextIdentity
import owner_commands


RUNTIME_KEY = 'google_service'
STATUS_KEY = 'google_connection_status'
MAX_BUNDLE_BYTES = 16384


class GoogleConfigurationError(ValueError):
    """Contains a fixed reason only, never a file path or private value."""


def configured_identity():
    account = os.getenv('SECRETARY_GOOGLE_EXPECTED_ACCOUNT','')
    project = os.getenv('SECRETARY_GOOGLE_EXPECTED_PROJECT','')
    if (not re.fullmatch(r'[A-Za-z0-9.!#$%&\x27*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9.-]{1,190}',account)
            or not re.fullmatch(r'[a-z][a-z0-9-]{4,61}[a-z0-9]',project)):
        raise GoogleConfigurationError('google_identity_configuration_required')
    return account,project


def parse_bundle(raw):
    try:
        expected_account,expected_project = configured_identity()
        if not isinstance(raw, bytes) or not 1 <= len(raw) <= MAX_BUNDLE_BYTES:
            raise ValueError
        def no_duplicates(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError
                result[key] = value
            return result
        value = json.loads(raw, object_pairs_hook=no_duplicates)
        expected = {'schema_version', 'client_id', 'client_secret', 'refresh_token',
                    'expected_account', 'granted_scopes', 'client_project_id'}
        if (not isinstance(value, dict) or set(value) != expected
                or type(value['schema_version']) is not int or value['schema_version'] != 1
                or value['expected_account'] != expected_account
                or value['client_project_id'] != expected_project
                or not isinstance(value['granted_scopes'], list)
                or len(value['granted_scopes']) != len(set(value['granted_scopes']))
                or not REQUIRED_SCOPES <= frozenset(value['granted_scopes']) <= REQUIRED_SCOPES | {GMAIL_SEND, DRIVE_READONLY}):
            raise ValueError
        return GoogleCredentials(client_id=value['client_id'], client_secret=value['client_secret'],
                                 refresh_token=value['refresh_token'], expected_account=expected_account,
                                 granted_scopes=frozenset(value['granted_scopes']))
    except Exception:
        raise GoogleConfigurationError('google_credentials_invalid') from None


def read_bundle(path):
    """Linux runtime reads one private read-only-mounted file; Windows uses its vault."""
    fd = None
    try:
        selected = Path(path)
        if (os.name != 'posix' or not selected.is_absolute()
                or selected.parent != Path('/run/secrets') or selected.is_symlink()):
            raise ValueError
        fd = os.open(selected, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or info.st_uid not in {0, os.geteuid()} or not 1 <= info.st_size <= MAX_BUNDLE_BYTES):
            raise ValueError
        raw = os.read(fd, MAX_BUNDLE_BYTES + 1)
        if len(raw) != info.st_size:
            raise ValueError
        return parse_bundle(raw)
    except GoogleConfigurationError:
        raise
    except Exception:
        raise GoogleConfigurationError('google_credentials_unavailable') from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def current_service(application):
    service = application.bot_data.get(RUNTIME_KEY)
    if (not isinstance(service, GoogleService) or application.bot_data.get('owner_stopping')
            or service.account.owner_id != owner_commands.configured_owner()
            or not service.state.account_is_current(service.account)):
        return None
    return service


async def start_google(application):
    application.bot_data[STATUS_KEY] = 'disabled'
    if os.getenv('SECRETARY_GOOGLE_ENABLED', '0') != '1':
        return
    if os.getenv('SECRETARY_ENV', 'dev') not in {'staging', 'production'}:
        return
    client = None
    try:
        expected_account,_ = configured_identity()
        owner = owner_commands.configured_owner()
        if type(owner) is not int or owner <= 0:
            raise GoogleConfigurationError('google_owner_missing')
        credentials = read_bundle(os.environ.get('GOOGLE_CREDENTIALS_FILE', ''))
        client = GoogleClient(credentials)
        async with asyncio.timeout(35):
            profile = await client.verify_account()
        if owner_commands.configured_owner() != owner or application.bot_data.get('owner_stopping'):
            raise GoogleConfigurationError('google_owner_changed')
        state = GoogleState()
        state.initialize()
        identity = OwnerContextIdentity(owner, owner)
        account = state.current_account(identity)
        if account is None:
            account = state.configure_account(identity, expected_account, verified_email=expected_account)
        if account.email != expected_account:
            raise GoogleConfigurationError('google_account_changed')

        def owner_current():
            return owner if (not application.bot_data.get('owner_stopping')
                             and owner_commands.configured_owner() == owner) else None

        async def send_owner(text):
            if owner_current() != owner or not state.account_is_current(account):
                raise GoogleConfigurationError('google_owner_changed')
            async with asyncio.timeout(8):
                await application.bot.send_message(chat_id=owner, text=text, parse_mode=None,
                    disable_web_page_preview=True, read_timeout=5, write_timeout=5,
                    connect_timeout=5, pool_timeout=5)

        service = GoogleService(client, state, account, send_owner=send_owner, current_owner=owner_current)
        application.bot_data[RUNTIME_KEY] = service
        if await service.start(profile=profile) != 'ready':
            raise GoogleConfigurationError('google_start_incomplete')
        if current_service(application) is not service:
            raise GoogleConfigurationError('google_owner_changed')
        application.bot_data[STATUS_KEY] = 'connected'
        if application.job_queue is not None:
            application.job_queue.run_repeating(poll_google, interval=90, first=90,
                                                name='google_mail', job_kwargs={'max_instances': 1})
    except BaseException as error:
        application.bot_data.pop(RUNTIME_KEY, None)
        application.bot_data[STATUS_KEY] = 'unavailable'
        if client is not None:
            try:
                async with asyncio.timeout(8):
                    await client.close()
            except Exception:
                pass
        if isinstance(error, asyncio.CancelledError):
            raise
        # Never log provider errors, response bodies, credentials or file paths.
        print('Google connection unavailable; secretary remains running.')


async def poll_google(context):
    service = current_service(context.application)
    if service is not None:
        try:
            await service.poll_mail()
        except Exception:
            print('Google mail check incomplete; no automatic replay.')


async def stop_google(application):
    service = application.bot_data.pop(RUNTIME_KEY, None)
    if service is not None:
        try:
            async with asyncio.timeout(8):
                await service.client.close()
        except Exception:
            print('Google client shutdown unconfirmed; other runtimes continue stopping.')
