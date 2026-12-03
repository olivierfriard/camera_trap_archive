"""Suggest and allocate sighting codes using camera initials and a shared daily series."""

import hashlib
import re

from sqlalchemy import text


class SightingCodeError(ValueError):
    """Report an unavailable automatic sighting code to the user."""


def next_sighting_code(conn, capture_date, user_code, camera, *, lock=False):
    """Allocate within the caller's insert transaction when lock=True (PostgreSQL)."""
    user_code = (user_code or '').strip()
    if not user_code:
        raise SightingCodeError('Il codice utente non è configurato.')
    prefix = f'A{capture_date:%y%m%d}{user_code}'
    if lock and conn.dialect.name == 'postgresql':
        key = int.from_bytes(hashlib.blake2b(('sighting-code:' + prefix).encode('utf8'), digest_size=8).digest(), signed=True)
        conn.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': key})
    escaped = prefix.replace('!', '!!').replace('%', '!%').replace('_', '!_')
    codes = conn.execute(text("SELECT code FROM sighting WHERE code LIKE :prefix ESCAPE '!'"),
                         {'prefix': escaped + '%'}).scalars().all()
    numbers = []
    for code in codes:
        suffix = re.fullmatch(r'[^0-9]*([0-9]{2})', code[len(prefix):])
        if suffix:
            numbers.append(int(suffix[1]))
    # Count legacy unnumbered sightings too; never fill gaps below an existing suffix.
    number = max([len(codes), *numbers]) + 1
    if number > 99:
        raise SightingCodeError(f'Progressivi da 01 a 99 esauriti per {prefix}. Inserisci un codice personalizzato.')
    initials = ''.join((camera.get(key) or '').strip()[:1].upper() for key in ('nome', 'cognome'))
    return f'{prefix}{initials}{number:02d}'
