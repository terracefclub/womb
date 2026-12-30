#!/usr/bin/env python3
"""Contained official-to-Nix migration, off-site recovery and rollback rehearsal.

Guest disks are purged when the run ends, pass or fail. Logs, the receipt and
bounded private failure evidence stay in the run directory.
"""
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys

from full import SafeArguments, convert_signals, private_json, purge, warm_output
from host import contained_driver, create_run, fingerprint, write_json


SCOPE = 'terrace-disposable-synthetic'
SERVICES = {'platform', 'documenso', 'windmill', 'vaultwarden'}
MINIMUM_FREE = 100 * 10**9


def offsite_target(path):
    """Split a private target file into its public half and its private key bytes."""
    value = private_json(Path(path))
    if set(value) != {'host', 'port', 'user', 'repository', 'hostKey', 'identityFile'}:
        raise ValueError()
    ipaddress.IPv4Address(value['host'])
    if type(value['port']) is not int or not 0 < value['port'] < 65536:
        raise ValueError()
    for name, pattern in [('user', r'[a-z][a-z0-9-]{0,31}'), ('repository', r'[A-Za-z0-9][A-Za-z0-9/_-]{0,127}'),
                          ('hostKey', r'ssh-ed25519 [A-Za-z0-9+/]{68}')]:
        if not re.fullmatch(pattern, value[name]):
            raise ValueError()
    identity = Path(value.pop('identityFile'))
    details = identity.lstat()
    if not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid() or details.st_mode & 0o077 or details.st_size > 4096:
        raise ValueError()
    return value, identity.read_bytes()


def accepted(scenario):
    """Require a finished scenario that covered every service."""
    if scenario.get('scope') != SCOPE or scenario.get('kind') != 'nix-migration' or scenario.get('failed'):
        raise RuntimeError()
    if scenario.get('checks', {}).get('allGuestsStopped') is not True:
        raise RuntimeError()
    steps = scenario.get('steps')
    if not isinstance(steps, list) or {step['service'] for step in steps} != SERVICES:
        raise RuntimeError()
    roles = [guest['role'] for guest in scenario['guests'] if guest['absent'] is True]
    if sorted(roles) != ['device', 'offsite', 'original', 'replacement']:
        raise RuntimeError()
    return steps


def execute(args):
    lock = os.environ['BUILD_LOCK']
    if sys.platform != 'linux' or os.geteuid() == 0 or not os.path.isabs(lock):
        raise ValueError()
    target, identity = offsite_target(args.offsiteStore) if args.offsiteStore else (None, None)
    parent = Path(args.output).resolve(strict=True)
    if not re.fullmatch(r'/[A-Za-z0-9/_.-]+', str(parent)):
        raise ValueError()
    if shutil.disk_usage(parent).free < MINIMUM_FREE:
        print('Less than 100 GB is available for guest disks; nothing started.', file=sys.stderr)
        raise RuntimeError()
    run, run_id = create_run(parent)
    print('Private run directory: ' + str(run), flush=True)
    write_json(run / 'controller.json', {'runId': run_id, 'controllerPid': os.getpid(), 'controllerStart': fingerprint(os.getpid())})
    root = run / 'driver-root'
    # In a directory that every purge empties, including one after a killed controller.
    key = run / 'escrow' / 'offsite-identity'
    try:
        if identity:
            with open(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
                stream.write(identity)
        output = warm_output(run, ['--impure', '--file', 'nix-migration-check.nix', '--argstr', 'runId', run_id,
                                   '--argstr', 'tfcSource', str(Path(args.tfcSource).resolve(strict=True)),
                                   '--argstr', 'offsiteStore', json.dumps(target, sort_keys=True), 'driver'],
                             lock, log_name='build', root=root)
        containment = contained_driver(run, run_id, [str(output / 'bin/nixos-test-driver'), '--no-interactive', '--keep-machine-state',
                                                     '--output_directory', str(run / 'evidence')], lock, runtime=7200, queue=3600, room=17)
        steps = accepted(private_json(run / 'evidence' / 'scenario-result.json'))
        write_json(run / 'receipt.json', {'schema': 1, 'scope': SCOPE, 'runId': run_id, 'complete': True, 'computeOff': True,
                                         'containment': containment, 'steps': len(steps), 'target': 'external' if target else 'guest', 'syntheticStatePurged': False})
    finally:
        if root.is_symlink():
            root.unlink()
        key.unlink(missing_ok=True)
        discard(run)
    print(f'Nix migration rehearsal complete: {len(steps)} steps passed, all owned compute is off and guest disks are purged.')


def discard(run):
    # The ordinary guards still apply: unit off, no tagged guest, owned paths.
    complete = private_json(run / 'receipt.json')['complete'] is True
    purge(run, confirmed=True, failed=not complete, owner=True)


def main():
    os.umask(0o077)
    parser = SafeArguments(description=__doc__)
    parser.add_argument('--output', required=True, help='Existing private parent directory for the run.')
    parser.add_argument('--tfcSource', required=True, help='Reviewed TFC checkout with the identity contract.')
    parser.add_argument('--offsiteStore', help='Private JSON file naming a prepared external SFTP target. Default: the store guest.')
    args = parser.parse_args()
    convert_signals()
    execute(args)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        print('Nix migration rehearsal rejected or failed; private evidence retained. No raw diagnostics emitted.', file=sys.stderr)
        sys.exit(1)
