"""Hold disposable guest journal text in memory and report only a fixed verdict."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from urllib.parse import unquote_to_bytes

import upgrade


MAX_JOURNAL = 4 * 1024 * 1024
CANDIDATE_UNITS = (
    '--unit=podman-terrace-ce-windmill-server.service',
    '--unit=terrace-ce-windmill-bootstrap.service',
)
CALLBACK_QUERY = re.compile(rb'/(?:user|api/oauth)/login_callback/keycloak\?', re.IGNORECASE)
CODE_LIKE = re.compile(rb'[a-zA-Z0-9._~-]{16,}')


def expected_codes(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as receipt:
        info = os.fstat(receipt.fileno())
        assert info.st_uid == 0 and info.st_mode == stat.S_IFREG | 0o600
        content = receipt.read(2049)
    assert 0 < len(content) <= 2048
    values = json.loads(content)
    assert isinstance(values, list) and 1 <= len(values) <= 16
    assert all(isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) for value in values)
    assert len(values) == len(set(values))
    return set(values)


def journal(options):
    programs = Path('/run/current-system/sw/bin')
    command = [
        str(programs / 'timeout'), '--kill-after=2s', '8s', str(programs / 'journalctl'),
        '--boot', '--quiet', '--no-pager', '--output=cat', *options,
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        content = process.stdout.read(MAX_JOURNAL + 1)
        process.stdout.close()
        assert process.wait() == 0 and len(content) <= MAX_JOURNAL
    return content


def contains_callback_material(content, codes):
    decoded = unquote_to_bytes(content)
    return bool(CALLBACK_QUERY.search(decoded)) or any(
        hashlib.sha256(match[0]).hexdigest() in codes
        for match in CODE_LIKE.finditer(decoded)
    )


def verify(condition, category):
    if not condition:
        raise AssertionError(category)


def main(args):
    assert len(args) == 1
    upgrade.disposable_guest()
    codes = expected_codes(args[0])
    units = (*CANDIDATE_UNITS, '--unit=nginx.service', '--unit=keycloak.service')
    app = journal(('--namespace=terrace-apps', *units))
    gateway = journal(units)
    verify(b'Windmill approved-user bootstrap completed' in app, 'missing bootstrap')
    verify(not contains_callback_material(app, codes), 'private journal')
    verify(not contains_callback_material(gateway, codes), 'default journal')
    print('Windmill callback journal check passed.')


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except Exception as error:
        category = 'evidence collection'
        for label in ('missing bootstrap', 'private journal', 'default journal'):
            if isinstance(error, AssertionError) and error.args == (label,):
                category = label
        print('Windmill callback journal check failed at ' + category + '. Diagnostics suppressed.', file=sys.stderr)
        raise SystemExit(1)
