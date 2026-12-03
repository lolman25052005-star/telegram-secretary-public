"""Student features require an explicit stable category grant for this recipient."""
import os
import re

from contact_directory import ContactDirectory


def student_access(key, *, directory=None):
    if (type(getattr(key,'owner_id',None)) is not int or key.owner_id <= 0
            or type(getattr(key,'chat_id',None)) is not int or key.chat_id <= 0 or key.chat_id == key.owner_id
            or not isinstance(getattr(key,'connection_id',None),str) or not 0<len(key.connection_id)<=256):
        return None
    raw = os.getenv('STUDENT_SERVICE_CATEGORY_IDS', '')
    if not re.fullmatch(r'[a-f0-9]{32}(?:,[a-f0-9]{32}){0,7}', raw):
        return None
    try:
        grants = tuple(sorted(set(raw.split(','))))
        revision, memberships = (directory or ContactDirectory()).academic_membership(
            key.owner_id, key.chat_id, grants)
        if memberships:
            return revision, tuple(sorted(memberships))
    except (OSError, RuntimeError, ValueError):
        return None
    return None
