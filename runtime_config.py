"""Read credentials without logging their values or loading local files implicitly."""
import os
from pathlib import Path


def read_secret(name, environ=None):
    env = os.environ if environ is None else environ
    value = env.get(name, '')
    filename = env.get(name + '_FILE', '')
    if value and filename:
        raise ValueError(f'Set only {name} or {name}_FILE')
    if filename:
        try:
            with Path(filename).open(encoding='utf-8') as source:
                value = source.read(4097)
        except (OSError, UnicodeError):
            raise ValueError(f'Cannot read {name}_FILE') from None
    value = value.strip()
    if not value or len(value) > 4096 or any(char.isspace() for char in value):
        raise ValueError(f'{name} is missing or malformed')
    return value


def validate_environment(token, environ=None):
    env = os.environ if environ is None else environ
    mode = env.get('SECRETARY_ENV', 'development')
    if mode not in {'development', 'staging', 'production'}:
        raise ValueError('Invalid SECRETARY_ENV')
    if mode != 'development':
        expected = env.get('EXPECTED_BOT_ID', '')
        if not expected.isascii() or not expected.isdecimal() or int(expected) <= 0:
            raise ValueError('Set a positive EXPECTED_BOT_ID for this environment')
        actual, separator, _ = token.partition(':')
        if not separator or actual != expected:
            raise ValueError('Telegram bot does not match EXPECTED_BOT_ID')
