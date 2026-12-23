"""End every Windmill session, token and MCP grant while Windmill is stopped.

A database restored from a snapshot also holds the sessions of that moment,
including ones that were ended later. Run this before the first start.
"""
import os
import subprocess
import sys

UNITS = ['podman-terrace-windmill-server.service', 'podman-terrace-windmill-worker.service']
# The published and the source-built release have different MCP tables.
TABLES = ['token', 'mcp_oauth_refresh_token', 'mcp_oauth_server_code']


class Rejected(Exception):
    """A fixed explanation that is safe to show."""


def query(statement):
    # The application role owns these tables. The superuser would run its triggers.
    try:
        result = subprocess.run(
            ['runuser', '-u', 'terrace_windmill', '--', 'psql', '-w', '-XqAt', '-v', 'ON_ERROR_STOP=1',
             '-h', '/run/postgresql', '-d', 'terrace_windmill'],
            input=statement.encode(), capture_output=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError):
        raise Rejected('the local Windmill database query failed') from None
    return result.stdout.decode().strip()


def stopped():
    for unit in UNITS:
        state = subprocess.run(['systemctl', 'show', '--property=ActiveState', '--value', unit],
                               capture_output=True, timeout=10, check=True).stdout.strip()
        if state not in (b'inactive', b'failed'):
            return False
    return True


def end(run=query, is_stopped=stopped):
    if not is_stopped():
        raise Rejected('stop the Windmill server and worker first')
    present = [name for name in TABLES if run(f"SELECT to_regclass('public.{name}') IS NOT NULL") == 't']
    if 'token' not in present:
        raise Rejected('the database has no Windmill token table')
    count = 'SELECT ' + ' + '.join(f'(SELECT count(*) FROM public.{name})' for name in present)
    before = int(run(count))
    run('BEGIN; ' + ' '.join(f'DELETE FROM public.{name};' for name in present) + ' COMMIT')
    if run(count) != '0':
        raise Rejected('sessions remain')
    if not is_stopped():
        raise Rejected('Windmill started meanwhile; stop it and run this again')
    return before


if __name__ == '__main__':
    try:
        if len(sys.argv) != 1 or os.geteuid() != 0:
            raise Rejected('run this command as root without arguments')
        print(f'Ended {end()} Windmill sessions, tokens and grants. Everyone signs in again.')
    except Rejected as error:
        print('Windmill sessions not ended: ' + str(error) + '.', file=sys.stderr)
        raise SystemExit(1)
    except Exception:
        print('Windmill sessions not ended; diagnostics suppressed.', file=sys.stderr)
        raise SystemExit(1)
