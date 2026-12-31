"""Move one production service from its official artifact to the Nix-built one.

  terrace-promote SERVICE --system PATH --evidence FILE [--bindings SHA256] [--dry-run]
  terrace-promote bindings --system PATH     propose Windmill's sign-in bindings for review
  terrace-promote status | abort | recover

SERVICE is vaultwarden, documenso or windmill. PATH is the system that has only
that service changed. --dry-run makes the read-only checks and prints the plan.
A failure, a timeout or `abort` puts the official service and its data back.
Design and limits: docs/nix-promotion.md.
"""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

import checks
from retained import EXPIRING, RETAINED, RETAINED_DATABASES, bounded, digest_query

GIB = 2**30
UNIT = 'terrace-promote-run.service'
HOLD_TAG = 'rollback-hold'
# What Windmill keeps finished jobs for when no setting says otherwise.
WINDMILL_JOB_SECONDS = 30 * 86400
# No Windmill worker serves a tag with this prefix, so a job that carries it cannot start.
HELD_JOB = 'terrace-held:'
PROFILE = Path('/nix/var/nix/profiles/system')
CURRENT = Path('/run/current-system')
SWITCH_LOCKS = [Path('/run/nixos/switch-to-configuration.lock'), Path('/var/lib/terrace-backup/lock')]
DEPLOY_LOCK = Path('/var/lib/terrace-production/deploy.lock')
BUSY = ['terrace-backup', 'terrace-backup-check', 'terrace-switch', 'nixos-rebuild-switch-to-configuration', 'nixos-upgrade']
BACKUP_UNITS = ['terrace-backup.service', 'terrace-backup-check.service']
BACKUP_TIMERS = ['terrace-backup.timer', 'terrace-backup-check.timer', 'terrace-backup-freshness.timer']
SERVER, WORKER = 'podman-terrace-windmill-server', 'podman-terrace-windmill-worker'

# `stop` is in order. `prepared` units hold results of the old system and run again on demand.
UNITS = {
    'vaultwarden': {
        'stop': ['terrace-vaultwarden-migrate', 'terrace-vaultwarden-migration-server', 'terrace-vaultwarden-bootstrap', 'vaultwarden'],
        'prepared': ['terrace-vaultwarden-inputs', 'terrace-vaultwarden-database'],
        'migrate': ['terrace-vaultwarden-migrate'],
        'start': ['vaultwarden', 'terrace-vaultwarden-bootstrap'],
        'active': ['vaultwarden'],
        'state': ['/var/lib/vaultwarden', '/var/lib/terrace-vaultwarden'],
        'own': r'(terrace-)?vaultwarden[a-z-]*\.service',
        'all': ['vaultwarden.service', 'terrace-vaultwarden-*.service'],
    },
    'documenso': {
        'stop': ['terrace-documenso-migrate', 'terrace-documenso-bootstrap', 'terrace-documenso'],
        'prepared': ['terrace-documenso-database', 'terrace-documenso-inputs', 'terrace-documenso-image'],
        'migrate': ['terrace-documenso-migrate', 'terrace-documenso-bootstrap'],
        'start': ['terrace-documenso'],
        'active': ['terrace-documenso'],
        'state': ['/var/lib/terrace-documenso'],
        'own': r'terrace-documenso[a-z-]*\.service',
        'all': ['terrace-documenso*.service'],
    },
    'windmill': {
        'stop': ['terrace-windmill-migrate', WORKER, 'terrace-windmill-bootstrap', SERVER],
        'prepared': ['terrace-windmill-db'],
        'migrate': ['terrace-windmill-migrate'],
        'start': [SERVER, WORKER],
        'active': [SERVER, WORKER],
        'state': ['/var/lib/terrace-windmill'],
        'own': r'(terrace|podman-terrace)-windmill[a-z-]*\.(service|timer)',
        'all': ['terrace-windmill-*.service', 'podman-terrace-windmill-*.service'],
    },
}
# These name the package set of the whole system. For nginx, `other_sites` compares the configuration itself.
SHARED_FILES = re.compile(r'dbus-1/(system|session)\.conf|terrace/promotion\.json|nginx/nginx\.conf'
                          r'|systemd/(system|user)/(nginx|dbus|dbus-broker|polkit)\.service(\.d/.*)?')
BINDINGS = ['subjects.json', 'subjects.proposed.json']
# In 'held' and 'snapshotted' nothing of the service has changed. From 'switching' on, its data comes back from the snapshot.
CHANGED = ('switching', 'switched', 'committing', 'restoring')


class Refused(Exception):
    """A fixed explanation that is safe to show. Nothing was changed."""


class Failed(Exception):
    """A step that did not succeed. The service goes back."""


def say(text):
    print(text, flush=True)


def write(path, value):
    """Survives a crash: either the old or the new content, never a part."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.new')
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as output:
        json.dump(value, output, indent=1)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def file_hash(path):
    with open(path, 'rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def program(path):
    return re.sub(r'^[a-z0-9]{32}-', '', Path(path).name)


def tree_hash(paths):
    """Content, names, owners and modes of files and directories."""
    total = hashlib.sha256()
    for root in paths:
        root = Path(root)
        for path in [root, *sorted(root.rglob('*'))] if root.is_dir() and not root.is_symlink() else [root]:
            info = path.lstat()
            kind = os.readlink(path) if path.is_symlink() else file_hash(path) if path.is_file() else ''
            total.update(f'{path}\0{info.st_mode}\0{info.st_uid}\0{info.st_gid}\0{kind}\n'.encode('utf-8', 'surrogateescape'))
    return total.hexdigest()


def flush(path):
    """Wait until the file system that holds `path` has written everything."""
    subprocess.run(['sync', '-f', str(path)], check=True)


def tree_size(path):
    return sum(entry.lstat().st_size for entry in Path(path).rglob('*') if not entry.is_dir()) if Path(path).is_dir() else 0


class Host:
    """Every command this program runs. The unit tests replace it."""

    def __init__(self, abort):
        self.abort, self.deadline = abort, None

    def left(self, timeout):
        if self.deadline is None:
            return timeout
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise Failed('the time limit passed')
        return min(timeout, left)

    def run(self, *command, timeout=30, data=None, check=True, source=None, env=None):
        """Run one command. Its output can carry private data, so it is never printed."""
        end = time.monotonic() + self.left(timeout)
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as supplied:
            if data is not None:
                supplied.write(data.encode())
                supplied.seek(0)
            child = subprocess.Popen(command, stdin=source or supplied, stdout=output, stderr=subprocess.DEVNULL, start_new_session=True,
                                     env={**os.environ, **env} if env else None)
            while True:
                try:
                    code = child.wait(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    aborted = self.abort is not None and self.abort.exists()
                    if aborted or time.monotonic() > end:
                        self.stop_group(child)
                        limit = self.deadline is not None and time.monotonic() >= self.deadline
                        raise Failed('stopped on request' if aborted else 'the time limit passed' if limit
                                     else f'{program(command[0])} took too long') from None
            output.seek(0)
            text = output.read().decode('utf-8', 'replace')
        if check and code:
            raise Failed(f'{program(command[0])} failed ({" ".join(command[1:3])})'[:160])
        return text if check else (code, text)

    @staticmethod
    def stop_group(child):
        """Stop the command and everything it started. A leftover activation would finish after the way back."""
        for sign in (signal.SIGTERM, signal.SIGKILL):
            end = time.monotonic() + 20
            while time.monotonic() < end:
                child.poll()
                try:
                    # Once, so that a script can still clean up. Then only look whether anything is left.
                    os.killpg(child.pid, sign)
                except (ProcessLookupError, PermissionError):
                    return
                sign = 0
                time.sleep(0.2)
        raise Failed('a stopped command left a process behind')

    def sql(self, query, database='postgres', timeout=60):
        return self.run('runuser', '-u', 'postgres', '--', 'psql', '-XAtqw', '-v', 'ON_ERROR_STOP=1', '-h', '/run/postgresql',
                        '-d', database, data=query + ';\n', timeout=timeout).strip()

    def state(self, unit):
        return self.run('systemctl', 'show', '--property=ActiveState', '--value', unit, timeout=10).strip()


class Promotion:
    def __init__(self, config, service, host=None, root=Path('/')):
        self.config, self.name = config, service
        self.root = root
        self.state = root / 'var/lib/terrace-promotion'
        self.gate = root / 'var/lib/terrace-promotion-gate'
        self.journal_path = self.state / 'journal.json'
        self.staging = self.state / 'staging'
        self.abort = root / 'run/terrace-promote-abort'
        self.host = host or Host(self.abort)
        self.steps = []
        self.journal = {}

    # Small helpers

    @contextlib.contextmanager
    def step(self, text):
        say(f'  ... {text}')
        before = time.monotonic()
        if self.host.abort is not None and self.host.abort.exists():
            raise Failed('stopped on request')
        self.host.left(1)
        yield
        seconds = round(time.monotonic() - before, 1)
        self.steps.append({'step': text, 'seconds': seconds})
        say(f'      done in {seconds:g} s')

    def mark(self, phase, **values):
        self.journal.update(values, phase=phase)
        write(self.journal_path, self.journal)

    def units(self, names):
        return [f'{name}.service' for name in names]

    def gate_file(self, kind):
        return self.gate / kind / self.name

    def close(self):
        """Only this program reaches the service, and nothing else starts it. Survives a reboot."""
        for kind in ('hold', 'block'):
            self.gate_file(kind).touch()
        self.issue_pass()
        flush(self.gate)

    def issue_pass(self):
        self.forget_pass()
        checks.PASS = secrets.token_hex(32)
        (self.gate / 'pass' / checks.PASS).touch()

    def forget_pass(self):
        for path in (self.gate / 'pass').iterdir():
            path.unlink()

    def pause_backups(self):
        """A backup from before the closing would miss data, and one during a restore would block it."""
        self.host.run('systemctl', 'stop', *BACKUP_TIMERS, timeout=60)

    def resume_backups(self):
        if self.journal.get('timers'):
            self.host.run('systemctl', 'start', *self.journal['timers'], timeout=60, check=False)

    def stop(self):
        for unit in self.units(UNITS[self.name]['stop']):
            self.host.run('systemctl', 'stop', unit, timeout=240)
        for unit in self.units(UNITS[self.name]['stop']):
            if self.host.state(unit) not in ('inactive', 'failed'):
                raise Failed(f'{unit} did not stop')

    def start(self, names):
        for unit in self.units(names):
            self.host.run('systemctl', 'reset-failed', unit, check=False)
            self.host.run('systemctl', 'start', unit, timeout=960)

    def serve(self):
        self.gate_file('block').unlink(missing_ok=True)
        self.start(UNITS[self.name]['start'])
        for unit in self.units(UNITS[self.name]['active']):
            # A start that a condition skipped also reports success.
            if self.host.state(unit) != 'active':
                raise Failed(f'{unit} is not running')

    def job_limits(self):
        """How long Windmill keeps finished jobs: now, and under the new system. None is for ever."""
        stored = self.host.sql("SELECT coalesce((SELECT value::text FROM global_settings WHERE name='retention_period_secs'), '')", 'terrace_windmill')
        now = int(stored) if re.fullmatch('-?[0-9]+', stored) else WINDMILL_JOB_SECONDS
        days = self.manifest(self.target)['services']['windmill'].get('jobRetentionDays')
        return [seconds if seconds > 0 else None for seconds in (now, 86400 * days if days else now)]

    def job_floor(self):
        """The new build deletes finished jobs by age as soon as it runs. Those that can reach the limit before the
        last comparison, which the time limit bounds, may be gone by then and that is no loss."""
        limits = [seconds for seconds in self.job_limits() if seconds]
        if not limits:
            return '-infinity'
        return self.host.sql(f"SELECT (now() - interval '{min(limits) - 60 * self.config['deadlineMinutes']} seconds')::text", 'terrace_windmill')

    def witness(self, bounds=None):
        """One-way digests of the data that must not change. None of it leaves PostgreSQL."""
        database = RETAINED_DATABASES[self.name]
        if bounds is None:
            bounds = {}
            if self.name == 'windmill':
                bounds = {'cutoff': self.host.sql("SELECT coalesce(max(completed_at)::text, '-infinity') FROM v2_job_completed", database),
                          'floor': self.job_floor(),
                          'until': self.host.sql(f"SELECT (now() + interval '{self.config['deadlineMinutes']} minutes')::text", database)}
        values = {name: self.host.sql(digest_query(bounded(rows, **bounds)), database, timeout=600) for name, rows in RETAINED[self.name].items()}
        if self.name == 'vaultwarden':
            values['signingKey'] = file_hash(self.root / 'var/lib/vaultwarden/rsa_key.pem')
        return {'bounds': bounds, 'values': values}

    def same_data(self, restored=False):
        """A restored database has not been open to Windmill, so there everything must be back."""
        expected = self.journal['witness']
        # An attempt by an earlier version of this command noted only the cutoff, and compared everything.
        bounds = expected['bounds'] if 'bounds' in expected else {'cutoff': expected['cutoff'] or ''}
        found = self.witness(bounds)['values']
        changed = sorted(name for name, value in expected['values'].items()
                         if found[name] != value and (restored or name not in EXPIRING))
        if changed:
            raise Failed('stored data changed: ' + ', '.join(changed))

    def snapshots(self):
        # This only reads, so a dropped connection is tried again.
        for attempt in (1, 2, 3):
            try:
                listed = json.loads(self.host.run('terrace-backup', 'restic', self.config['backupTarget'], '--no-lock', '--no-cache',
                                                  'snapshots', '--json', timeout=300))
                return {item['id']: item for item in listed}
            except (Failed, ValueError):
                if attempt == 3 or self.host.abort is not None and self.host.abort.exists():
                    raise
                time.sleep(5)

    def running_artifact(self, manifest):
        """The process that answers is the one from this system, not a leftover."""
        service = manifest['services'][self.name]
        if self.name == 'vaultwarden':
            pid = self.host.run('systemctl', 'show', '--property=MainPID', '--value', 'vaultwarden.service').strip()
            environment = (self.root / f'proc/{pid}/environ').read_bytes().split(b'\0')
            folder = f'WEB_VAULT_FOLDER={service["artifacts"][0]}/share/vaultwarden/vault'
            if folder.encode() not in environment:
                raise Failed('the running server uses another web vault')
            return
        for container in service['containers']:
            wanted = self.host.run('podman', 'image', 'inspect', '--format', '{{.Id}}', service['image']).strip()
            found = self.host.run('podman', 'inspect', '--format', '{{.Image}}', container).strip()
            if not wanted or wanted.removeprefix('sha256:') != found.removeprefix('sha256:'):
                raise Failed(f'{container} runs another image')

    def alerts(self):
        """One monitoring cycle that remembers and sends nothing. Returns what it would report."""
        with tempfile.TemporaryDirectory(prefix='terrace-promote-') as private:
            code, text = self.host.run(*self.config['monitor'], '--state', private + '/state', timeout=120, check=False)
        opened = [' '.join(line.split()[1:]) for line in text.splitlines() if line.startswith('opened ')]
        return opened if code == 0 or opened else ['the monitoring cycle did not work']

    def functional(self, manifest):
        checks.functional(self.name, self.config, manifest['services'][self.name])

    def verify(self, manifest, returning=False):
        with self.step('check: the running program is the intended one'):
            if self.manifest(CURRENT.resolve()) != manifest:
                raise Failed('another system is active')
            self.running_artifact(manifest)
        with self.step('check: sign in through the identity provider, write one test record and read it back'):
            self.functional(manifest)
        for path in self.config['extraChecks']:
            with self.step(f'check: {program(path)}'):
                self.host.run(path, self.name, timeout=120, env={'TERRACE_PROMOTION_PASS': checks.PASS})
        with self.step('check: failed units and alerts'):
            if returning:
                self.own_health()
            else:
                self.quiet()

    def own_failures(self):
        rows = self.host.run('systemctl', 'list-units', '--state=failed', '--plain', '--no-legend', '--no-pager').splitlines()
        return [row.split()[0] for row in rows if row.split() and re.fullmatch(UNITS[self.name]['own'], row.split()[0])]

    def own_health(self):
        """On the way back only this service counts. Another problem must not keep it closed."""
        if failed := self.own_failures():
            raise Failed('failed: ' + ', '.join(failed))
        if opened := self.alerts():
            self.journal['alerts'] = opened
            say('  NOTE   monitoring reports something else that needs attention: ' + ', '.join(opened))

    def quiet(self, patience=60):
        end = time.monotonic() + patience
        while opened := self.alerts():
            if time.monotonic() > end:
                raise Failed('monitoring would alert: ' + ', '.join(opened))
            time.sleep(5)

    # Preconditions. Each reads only, and returns what it found.

    def need(self, condition, message):
        if not condition:
            raise Refused(message)

    def manifest(self, system):
        try:
            value = json.loads((Path(system) / 'etc/terrace/promotion.json').read_text())
            assert value['schema'] == 1
            return value
        except (OSError, ValueError, KeyError, AssertionError, TypeError):
            raise Refused(f'{system} has no promotion manifest, so it is not a system prepared for this command') from None

    def check_idle(self):
        self.need(not self.journal_path.exists(), 'an earlier attempt is unfinished; run `terrace-promote recover` first')
        for unit in BUSY:
            self.need(self.host.state(unit + '.service') in ('inactive', 'failed'), f'{unit} is running')
        for path in SWITCH_LOCKS:
            path = self.root / path.relative_to('/')
            if path.exists():
                with open(path) as held:
                    try:
                        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        raise Refused(f'another operation holds {path}') from None
        return 'no other deployment, backup or attempt is running'

    def check_system(self):
        current, target = CURRENT.resolve(), self.target
        self.need(PROFILE.resolve() == current, 'the running system is not the one that starts at boot; deploy or roll back first')
        before, after = self.manifest(current), self.manifest(target)
        self.need(before['hostName'] == after['hostName'] == socket.gethostname(), 'the system was built for another host')
        self.need(before['services'].keys() == after['services'].keys(), 'the system adds or removes a service')
        for name, service in before['services'].items():
            wanted = 'nix' if name == self.name else service['runtime']
            self.need(after['services'][name]['runtime'] == wanted, f'the system has the wrong {name}')
            if name != self.name:
                self.need(after['services'][name] == service, f'the system also changes {name}')
        self.need(self.name in before['services'], f'{self.name} is not enabled on this host')
        old, new = before['services'][self.name], after['services'][self.name]
        self.need(old['runtime'] == 'official', f'{self.name} already runs the Nix build')
        for key in ('hostname', 'port', 'inputs', 'fixed'):
            self.need(old[key] == new[key], f'the system also changes the {key} of {self.name}')
        for part in ('kernel', 'initrd', 'kernel-params', 'systemd'):
            self.need(self.part(current, part) == self.part(target, part), f'the system also changes the {part}')
        changed = self.changed_files(current, target)
        other = [name for name in changed if not self.own_file(name) and not SHARED_FILES.fullmatch(name)]
        self.need(not other, 'the system also changes ' + ', '.join(other[:5]))
        self.need(self.other_sites(current) == self.other_sites(target), 'the system also changes the gateway of another site')
        self.need(self.activation(current) == self.activation(target), 'the system also changes users or another activation step')
        return f'only {self.name} changes ({len(changed)} files in /etc)'

    def own_file(self, name):
        unit = re.fullmatch(r'systemd/system/([^/]+?)(\.d/.*)?', name) or re.fullmatch(r'systemd/system/[^/]+\.(?:wants|requires|upholds)/([^/]+)', name)
        return bool(unit and re.fullmatch(UNITS[self.name]['own'], unit[1]))

    def other_sites(self, system):
        """The gateway configuration without this service's own server blocks."""
        path = Path(system) / 'etc/nginx/nginx.conf'
        if not path.exists():
            unit = (Path(system) / 'etc/systemd/system/nginx.service').read_text()
            path = Path(re.search(r"/nix/store/[^\s']+-nginx\.conf", unit)[0])
        name = self.config['services'][self.name]['hostname']
        parts = re.split(r'(?m)^(?=[ \t]*server \{)', path.read_text())
        own = re.compile(r'server_name[^;]*\s' + re.escape(name) + r'[\s;]')
        gateway = [self.after_block(part) if own.search(part) else part for part in parts]
        unit = (Path(system) / 'etc/systemd/system/nginx.service').read_text()
        return gateway, re.sub(r'/nix/store/[a-z0-9]{32}-(nginx\.conf|unit-script-nginx-pre-start)', r'\1', unit)

    @staticmethod
    def after_block(text):
        """What follows the first complete block in braces."""
        depth = 0
        for position, letter in enumerate(text):
            depth += (letter == '{') - (letter == '}')
            if letter == '}' and not depth:
                return text[position + 1:]
        return ''

    def activation(self, system):
        """The activation script without the names of the system and its /etc, which `changed_files` compares."""
        text = (Path(system) / 'activate').read_text()
        return re.sub(r'/nix/store/[a-z0-9]{32}-(nixos-system-[^\s\'"/]*|etc)(?=[\s\'"/])', r'\1', text)

    def part(self, system, name):
        path = Path(system) / name
        return path.read_text() if name == 'kernel-params' else str(path.resolve())

    def changed_files(self, old, new):
        """Everything in /etc that differs, by content. A unit linked from a target counts when the link comes or goes."""
        def listed(directory, prefix=''):
            found = {}
            for path in directory.iterdir():
                name = prefix + path.name
                if path.is_dir():
                    found.update(listed(path, name + '/'))
                else:
                    found[name] = path.resolve()
            return found

        def differs(name):
            if name not in before or name not in after:
                return True
            if before[name] == after[name] or re.search(r'\.(wants|requires|upholds)/', name):
                return False
            first, second = before[name], after[name]
            return not (first.is_file() and second.is_file() and first.read_bytes() == second.read_bytes())
        before, after = listed(Path(old) / 'etc'), listed(Path(new) / 'etc')
        return sorted(name for name in before.keys() | after.keys() if differs(name))

    def check_artifact(self):
        proof = self.evidence['services'][self.name]
        artifacts = self.manifest(self.target)['services'][self.name]['artifacts']
        self.need([row['path'] for row in proof['artifacts']] == artifacts, 'this is not the artifact that the rehearsal proved')
        for row in proof['artifacts']:
            code, _ = self.host.run('nix-store', '--verify-path', row['path'], timeout=900, check=False)
            self.need(code == 0, 'the artifact on this host is damaged; copy the system again')
            found = self.host.run('nix-store', '--query', '--hash', row['path'], timeout=60).strip()
            self.need(found == row['narHash'], 'the artifact on this host differs from the rehearsed one')
        run = self.evidence['rehearsal']
        self.need(run['complete'] is True and run['target'] == 'external',
                  'the rehearsal in the evidence did not finish on a cloud host')
        return f'exactly the artifact of rehearsal {run["runId"][:8]}'

    def check_gate(self):
        verdict = self.evidence['services'][self.name]['gate']
        self.need(verdict['passed'] is True, 'the release gate did not pass for this artifact')
        age = (datetime.datetime.now(datetime.timezone.utc).date() - datetime.date.fromisoformat(verdict['evaluated'])).days
        self.need(0 <= age <= self.config['gateMaxAgeDays'], f'the release gate result is {age} days old; scan again')
        if self.name == 'vaultwarden':
            webvault = verdict['subject'].get('webvault')
            self.need(webvault, 'the evidence has no web vault verdict; scan and write the evidence again')
            artifacts = self.manifest(self.target)['services'][self.name]['artifacts']
            self.need([webvault['storePath']] == artifacts, 'the release gate judged another web vault')
        if 'archiveSha256' in verdict['subject']:
            [path] = self.manifest(self.target)['services'][self.name]['artifacts']
            self.need(file_hash(path) == verdict['subject']['archiveSha256'], 'the release gate judged another file')
        return f'passed {age} day(s) ago'

    def check_running(self):
        for unit in self.units(UNITS[self.name]['active']):
            self.need(self.host.state(unit) == 'active', f'{unit} is not running now')
        for path in UNITS[self.name]['state']:
            path = self.root / path.lstrip('/')
            self.need(path.is_dir() and not path.is_symlink() and not path.is_mount(), f'{path} is not an ordinary directory')
        return 'the service is running'

    def check_backup(self):
        code, text = self.host.run('terrace-backup', 'age', timeout=30, check=False)
        self.need(code == 0, 'the regular backup is stale, failed or unverified (`terrace-backup age`)')
        self.need(f'target {self.config["backupTarget"]}: ok' in text, 'the backup target is not configured on this host')
        status = (self.root / f'var/lib/terrace-backup/status/{self.config["backupTarget"]}.env').read_text()
        self.need(re.search(r'^check_last_ok=1$', status, re.M), 'no backup has been verified yet (`terrace-backup check`)')
        self.need(self.snapshots(), 'the backup repository holds no snapshot')
        return 'fresh and verified, and the repository answers'

    def check_space(self):
        rows = [row.split('|') for row in self.host.sql('SELECT datname, pg_database_size(datname) FROM pg_database').splitlines()]
        sizes = {name: int(size) for name, size in rows}
        directory = self.host.sql('SHOW data_directory')
        total = sum(sizes.values())
        files = sum(tree_size(path) for path in self.config['backupPaths'])
        images = sum(Path(path).stat().st_size for path in self.manifest(self.target)['services'][self.name]['artifacts'] if Path(path).is_file())
        # The dump, its restored copy with a throwaway cluster, a second copy of this database and the unpacked image.
        wanted = [(self.state, 2 * total + files), ('/var/lib/terrace-backup', total),
                  (directory, sizes[RETAINED_DATABASES[self.name]] + 2 * GIB), ('/var/lib/containers', 4 * images)]
        disks = {}
        for path, size in wanted:
            path = Path(path)
            while not path.exists():
                path = path.parent
            row = disks.setdefault(path.stat().st_dev, [path, 5 * GIB])
            row[1] += size
        for path, size in disks.values():
            free = shutil.disk_usage(path).free
            self.need(free >= size, f'{path} needs {size / GIB:.0f} GiB free and has {free / GIB:.0f}')
        return ', '.join(f'needs {size / GIB:.1f} GiB, {shutil.disk_usage(path).free / GIB:.0f} free' for path, size in disks.values())

    def check_access(self):
        checks.canary(self.config['canaryFile'])
        names = [self.config['identityHostname'], self.manifest(CURRENT.resolve())['services'][self.name]['hostname']]
        days = min(checks.certificate_days(name, self.config) for name in names)
        self.need(days >= 7, f'a certificate expires in {days} days; renew it first')
        browser = checks.Browser(set(names), self.config['addresses'], self.config['authority'])
        status, _ = browser.json(f'https://{names[0]}/realms/terrace/.well-known/openid-configuration')
        self.need(status == 200, 'the identity provider does not answer')
        return f'identity provider answers, certificates valid {days} more days'

    def check_alerts(self):
        opened = self.alerts()
        self.need(not opened, 'monitoring already reports: ' + ', '.join(opened))
        return 'monitoring reports nothing'

    def check_windmill(self):
        value = self.host.sql("SELECT coalesce((SELECT value::text FROM global_settings WHERE name='instance_python_version'), '')", 'terrace_windmill')
        self.need('3.13' not in value, 'Windmill has Python 3.13 stored as its version; set it to 3.12 (docs/windmill-host.md)')
        locked = self.host.sql(r"SELECT count(*) FROM script WHERE NOT archived AND NOT deleted AND (lock ~ '^\s*#\s*py\s*:\s*3\.13' OR language::text = 'python3' AND content ~ '#\s*py\s*:?\s*3\.?13')", 'terrace_windmill')
        self.need(locked == '0', f'{locked} Windmill script(s) are locked to Python 3.13; lock them again with 3.12 (docs/windmill-host.md)')
        flows = self.host.sql(r"SELECT (SELECT count(*) FROM flow WHERE NOT archived AND value::text ~ '#\s*py\s*:\s*3\.13')"
                              r" + (SELECT count(*) FROM app_version WHERE value::text ~ '#\s*py\s*:\s*3\.13' AND id IN (SELECT versions[array_upper(versions, 1)] FROM app))",
                              'terrace_windmill')
        self.need(flows == '0', f'{flows} Windmill flow(s) or app(s) have a step locked to Python 3.13; lock them again with 3.12')
        proposal = Path(self.manifest(CURRENT.resolve())['services']['windmill']['inputs']) / 'subjects.proposed.json'
        self.need(self.bindings, 'run `terrace-promote bindings`, review the file and pass its SHA-256 with --bindings')
        self.need(proposal.is_file() and file_hash(proposal) == self.bindings, 'the reviewed sign-in bindings are not the proposed ones')
        due = self.host.sql(f"SELECT count(*) FROM v2_job_queue WHERE NOT running AND scheduled_for < now() + interval '{self.config['deadlineMinutes']} minutes'", 'terrace_windmill')
        if due != '0':
            say(f'  NOTE   {due} Windmill job(s) are due in the next {self.config["deadlineMinutes"]} minutes. They are held while the service is closed '
                'and run late, once, when it is open again.')
        now, wanted = self.job_limits()
        if wanted and (not now or wanted < now):
            old = self.host.sql(f"SELECT count(*) FROM v2_job_completed WHERE completed_at <= now() - interval '{wanted} seconds'", 'terrace_windmill')
            say(f'  NOTE   The new system keeps finished Windmill jobs for {wanted // 86400} days. {old} older one(s) are deleted for good when it starts.')
        expiring = self.host.sql(f"SELECT count(*) FROM v2_job_completed WHERE completed_at <= '{self.job_floor()}'", 'terrace_windmill')
        if expiring != '0':
            say(f'  NOTE   {expiring} finished Windmill job(s) reach their age limit before the time limit of this move, or already have. '
                'Windmill may delete them meanwhile, so their loss does not count as one.')
        return 'no Python 3.13, sign-in bindings reviewed'

    def running_jobs(self):
        """A job that waits for an approval stays in the queue and is not running."""
        return self.host.sql('SELECT count(*) FROM v2_job_queue WHERE running AND coalesce(suspend, 0) = 0', 'terrace_windmill')

    def hold_jobs(self):
        """Take every queued job away from the workers. The snapshot then holds them like that too."""
        return self.host.sql(f"WITH held AS (UPDATE v2_job_queue SET tag = '{HELD_JOB}' || tag WHERE tag NOT LIKE '{HELD_JOB}%' RETURNING 1) "
                             'SELECT count(*) FROM held', 'terrace_windmill')

    def release_jobs(self):
        """Give held jobs back their own tag. Only when the data that stays is decided, or nothing was run."""
        self.host.sql(f"UPDATE v2_job_queue SET tag = substr(tag, {len(HELD_JOB) + 1}) WHERE tag LIKE '{HELD_JOB}%'", 'terrace_windmill')

    def drain(self, patience, hold=False):
        """A job that is cut off here could run again. With `hold`, no other job can start afterwards."""
        end = time.monotonic() + patience
        while True:
            if self.running_jobs() == '0':
                if not hold:
                    return None
                held = self.hold_jobs()
                # A worker may have taken a job just before it was held.
                if self.running_jobs() == '0':
                    return int(held)
                self.release_jobs()
            if time.monotonic() > end:
                raise Failed('a Windmill job keeps running; try again when it is done')
            time.sleep(2)

    def preconditions(self):
        listed = [('Nothing else is running', self.check_idle), ('System', self.check_system), ('Service', self.check_running),
                  ('Artifact', self.check_artifact), ('Release gate', self.check_gate), ('Backup', self.check_backup),
                  ('Disk space', self.check_space), ('Sign-in', self.check_access), ('Alerts', self.check_alerts)]
        if self.name == 'windmill':
            listed.append(('Windmill', self.check_windmill))
        refused = 0
        for title, check in listed:
            try:
                say(f'  PASS   {title}: {check()}')
            except (Refused, Failed, checks.CheckFailed) as error:
                refused += 1
                say(f'  REFUSE {title}: {error}')
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                refused += 1
                say(f'  REFUSE {title}: could not be checked')
        self.note_names()
        return refused

    def note_names(self):
        """DNS is outside this host, so a surprise is shown and not judged."""
        name = self.config['services'][self.name]['hostname']
        try:
            found = sorted({row[4][0] for row in socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)})
            say(f'  NOTE   {name} resolves here to {", ".join(found)}. Visitors use public DNS, which this command cannot see.')
        except OSError:
            say(f'  NOTE   {name} does not resolve on this host.')

    def plan(self):
        minutes = self.config['deadlineMinutes']
        last = re.search(r'^backup_last_duration=([0-9]+)$', (self.root / f'var/lib/terrace-backup/status/{self.config["backupTarget"]}.env').read_text(), re.M)
        irreversible = self.name == 'windmill'
        say(f'\nPlan for {self.name}:')
        for text in ['Sign in and write one test record on the official service. If that fails, nothing starts.',
                     'Load the new image while the official service still answers.' if self.name != 'vaultwarden' else 'Nothing to load beforehand.',
                     f'Close {self.name} to visitors (they see "503") and stop it. The outage starts here.'
                     + (' Queued jobs are held until the service is open again.' if irreversible else ''),
                     f'Take an encrypted off-site snapshot, keep it, restore it here and compare it (the last backup took {last[1] if last else "?"} s).',
                     f'Switch to {self.target.name}. A reboot still starts the official system.',
                     'Run the migration' + (' (Windmill\'s database cannot go back by itself; only the snapshot can)' if irreversible else '') + ' and start the new build.',
                     'Check the running program, stored data, sign-in, one test record and alerts.',
                     'Make the new system the one that starts at boot, and open the service again. The outage ends here.']:
            say(f'  - {text}')
        say(f'If a check fails, or {minutes} minutes pass after closing, the official service and its data come back by themselves.')

    # The change

    def promote(self):
        original = CURRENT.resolve()
        before, after = self.manifest(original), self.manifest(self.target)
        self.host.deadline = time.monotonic() + 60 * self.config['deadlineMinutes']
        with self.step('sign in and write one test record on the official service'):
            self.functional(before)
        if self.name != 'vaultwarden':
            with self.step('load the new image'):
                for path in after['services'][self.name]['artifacts']:
                    self.host.run('podman', 'load', '--quiet', '--input', path, timeout=1800)
        if self.name == 'windmill':
            with self.step('wait until no Windmill job is running'):
                self.drain(600)
        # The limit covers the outage, so the preparation above does not use it up.
        self.host.deadline = time.monotonic() + 60 * self.config['deadlineMinutes']
        timers = [timer for timer in BACKUP_TIMERS if self.host.state(timer) == 'active']
        self.mark('held', service=self.name, original=str(original), target=str(self.target), started=int(time.time()),
                  evidence=self.evidence_hash, timers=timers)
        with self.step('pause the regular backups'):
            self.pause_backups()
            for unit in BACKUP_UNITS:
                if self.host.state(unit) not in ('inactive', 'failed'):
                    raise Failed(f'{unit} started meanwhile')
        with self.step(f'close {self.name} to visitors and stop it'):
            self.close()
            if self.name == 'windmill':
                self.journal['heldJobs'] = self.drain(60, hold=True)
            self.stop()
            if self.name == 'windmill':
                # The server could still add jobs after the first hold. Now it and the worker are down.
                self.journal['heldJobs'] += int(self.hold_jobs())
            self.mark('held', stopped=int(time.time()))
            self.journal['witness'] = self.witness()
        self.snapshot()
        self.mark('switching')
        with self.step('switch to the new system'):
            self.activate(self.target)
        self.mark('switched')
        with self.step('migrate and start the new build'):
            self.start(UNITS[self.name]['migrate'])
            if self.name == 'windmill':
                # People without a reviewed binding lose their sessions here and sign in again.
                self.host.run(str(self.target / 'sw/bin/terrace-windmill-bindings'), 'approve', self.bindings, timeout=60)
            self.serve()
        with self.step('check: stored data is unchanged'):
            self.same_data()
        self.verify(after)
        self.commit()

    def snapshot(self):
        with self.step('take an encrypted off-site snapshot'):
            before = self.snapshots()
            self.host.run('systemctl', 'start', 'terrace-backup.service', timeout=6 * 3600)
            new = [item for key, item in self.snapshots().items() if key not in before]
            if len(new) != 1:
                raise Failed('the backup made no snapshot of its own')
            target = self.config['backupTarget']
            # Retention groups by tags, so a tagged snapshot is not rotated away. A tag gives a new id.
            self.host.run('terrace-backup', 'restic', target, 'tag', '--add', HOLD_TAG, new[0]['id'], timeout=300)
            [kept] = [key for key, item in self.snapshots().items()
                      if item['time'] == new[0]['time'] and HOLD_TAG in item.get('tags', [])]
        with self.step('restore the snapshot next to the live data and compare it'):
            self.discard_staging()
            self.staging.parent.mkdir(mode=0o711, exist_ok=True)
            self.host.run('terrace-backup-restore', '--target', self.config['backupTarget'], '--snapshot', kept,
                          '--dest', str(self.staging), timeout=6 * 3600)
            report = (self.staging / 'reconciliation.txt').read_text().splitlines()
            if report[-1:] != ['RECONCILIATION OK'] or not self.dump().stat().st_size:
                raise Failed('the restored snapshot does not match the live data')
            made = (self.staging / 'files/var/lib/terrace-backup/dumps/created-at').read_text().strip()
            if datetime.datetime.fromisoformat(made).timestamp() < self.journal['stopped']:
                raise Failed('the snapshot is older than the closing of the service')
            flush(self.staging)
        self.mark('snapshotted', snapshot=kept, copy=tree_hash(self.kept_paths()))

    def kept_paths(self):
        """The parts of the restored copy that the way back uses."""
        paths = [self.dump(), *(self.staging / 'files' / path.lstrip('/') for path in UNITS[self.name]['state'])]
        if self.name == 'windmill':
            inputs = self.staging / 'files' / self.config['services']['windmill']['inputs'].lstrip('/')
            paths += [path for path in (inputs / name for name in BINDINGS) if path.exists()]
        return paths

    def sound_copy(self):
        """The copy can be damaged after a power loss. The snapshot off-site is not."""
        try:
            sound = tree_hash(self.kept_paths()) == self.journal['copy']
        except OSError:
            sound = False
        if not sound:
            say('      the local copy is damaged; fetching the snapshot again')
            self.discard_staging()
            self.host.run('terrace-backup-restore', '--target', self.config['backupTarget'], '--snapshot', self.journal['snapshot'],
                          '--dest', str(self.staging), timeout=6 * 3600)
            if tree_hash(self.kept_paths()) != self.journal['copy']:
                raise Failed('the snapshot fetched again differs from the first copy')

    def dump(self):
        return self.staging / f'files/var/lib/terrace-backup/dumps/postgresql/{RETAINED_DATABASES[self.name]}.dump'

    def activate(self, system):
        self.host.run('systemctl', 'stop', *self.units(UNITS[self.name]['prepared']), timeout=120)
        # 4 means that some unit of the host failed. It counts here only if it is one of this service.
        code, _ = self.host.run(str(system / 'bin/switch-to-configuration'), 'test', timeout=900, check=False)
        self.pause_backups()
        if CURRENT.resolve() != system.resolve() or code not in (0, 4) or (code and self.own_failures()):
            raise Failed('the system did not switch cleanly')

    def boot_default(self, system):
        if PROFILE.resolve() != system.resolve():
            self.host.run('nix-env', '--profile', str(PROFILE), '--set', str(system), timeout=120)
        self.host.run(str(system / 'bin/switch-to-configuration'), 'boot', timeout=300)

    def commit(self):
        self.mark('committing')
        with self.step('start this system at boot from now on'):
            self.boot_default(Path(self.journal['target']))
        self.finish('promoted')

    def finish(self, outcome):
        # From here a repeated run only tidies up. The service already has its final data.
        self.host.deadline = self.host.abort = None
        self.mark('settled', outcome=outcome, closed=int(time.time()) - self.journal['started'])
        self.settle()

    def settle(self):
        self.gate_file('block').unlink(missing_ok=True)
        self.gate_file('hold').unlink(missing_ok=True)
        self.forget_pass()
        self.discard_staging()
        self.resume_backups()
        if self.name == 'windmill':
            # The outcome is final, so the queue that is here now is the only one that runs.
            self.release_jobs()
        self.receipt(self.journal['outcome'], self.journal['closed'])
        self.journal_path.unlink()

    def discard_staging(self):
        # It is a readable copy of the data, so it does not stay.
        if (self.staging / 'pgdata/postmaster.pid').exists():
            # The restore helper was cut off before it stopped its throwaway cluster.
            self.host.run('runuser', '-u', 'terrace-restore', '--', 'pg_ctl', '--pgdata', str(self.staging / 'pgdata'),
                          '--mode', 'immediate', 'stop', timeout=60, check=False)
        if self.staging.exists():
            shutil.rmtree(self.staging)

    def receipt(self, outcome, closed, reason=None):
        moment = datetime.datetime.now(datetime.timezone.utc)
        path = self.state / 'receipts' / f'{moment:%Y%m%dT%H%M%SZ}-{self.name}.json'
        write(path, {'schema': 1, 'service': self.name, 'outcome': outcome, 'finished': moment.isoformat(timespec='seconds'),
                     'reason': reason or self.journal.get('reason'), 'closedSeconds': closed,
                     **{key: self.journal.get(key) for key in ('original', 'target', 'snapshot', 'evidence', 'alerts', 'heldJobs')}, 'steps': self.steps})
        say(f'  Receipt: {path}')

    # The way back

    def restore_database(self):
        """Put the snapshot's database in place. Safe to repeat after an interruption."""
        name = RETAINED_DATABASES[self.name]
        aside = name + '_promoted'
        present = set(self.host.sql('SELECT datname FROM pg_database').splitlines())
        for database in {name, aside} & present:
            self.host.sql(f"SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE datname='{database}'")
        if aside not in present:
            self.host.sql(f'ALTER DATABASE {name} RENAME TO {aside}')
        elif name in present:
            # An interrupted restore. The promoted copy is still aside.
            self.host.sql(f'DROP DATABASE {name}')
        with self.dump().open('rb') as archive:
            self.host.run('runuser', '-u', 'postgres', '--', 'pg_restore', '--no-password', '--exit-on-error', '--create',
                          '-h', '/run/postgresql', '--dbname=postgres', source=archive, timeout=3600)

    def restore_tree(self, path):
        source, live = self.staging / 'files' / path.lstrip('/'), self.root / path.lstrip('/')
        new, old = live.with_name(live.name + '.restored'), live.with_name(live.name + '.promoted')
        if new.exists():
            shutil.rmtree(new)
        self.host.run('cp', '--archive', str(source), str(new), timeout=3600)
        if live.exists():
            if old.exists():
                shutil.rmtree(old)
            live.rename(old)
        new.rename(live)
        if old.exists():
            shutil.rmtree(old)
        flush(live)

    def restore_bindings(self, inputs):
        # An approval that outlived the rollback would keep sessions made in between.
        for name in BINDINGS:
            source, live = self.staging / 'files' / inputs.lstrip('/') / name, self.root / inputs.lstrip('/') / name
            if source.exists():
                self.host.run('cp', '--archive', str(source), str(live))
            else:
                live.unlink(missing_ok=True)

    def go_back(self, reason):
        """Return to the official service. Repeating it from any point gives the same result."""
        phase, original = self.journal['phase'], Path(self.journal['original'])
        say(f'\nGoing back to the official {self.name}: {reason}')
        # The way back has its own limits per step and cannot be aborted.
        self.host.deadline = self.host.abort = None
        self.journal.setdefault('reason', reason)
        try:
            manifest = self.manifest(original)
            with self.step(f'keep {self.name} closed and stop it'):
                self.close()
                self.pause_backups()
                self.host.run('systemctl', 'stop', *BACKUP_UNITS, timeout=120)
                self.stop()
                # A unit that failed on the way would keep monitoring red.
                self.host.run('systemctl', 'reset-failed', *UNITS[self.name]['all'], check=False)
            if phase in CHANGED:
                self.mark('restoring')
                if PROFILE.resolve() != original:
                    with self.step('start the official system at boot again'):
                        self.boot_default(original)
                # The data comes first: units that check it would fail during the switch.
                with self.step('put the data of the snapshot back'):
                    self.sound_copy()
                    self.restore_database()
                    for path in UNITS[self.name]['state']:
                        self.restore_tree(path)
                    if self.name == 'windmill':
                        self.restore_bindings(manifest['services']['windmill']['inputs'])
                    self.same_data(restored=True)
                with self.step('switch back to the official system'):
                    self.activate(original)
                if self.name == 'windmill':
                    with self.step('end every Windmill session, so none that was ended comes back'):
                        self.host.run('terrace-windmill-end-sessions', timeout=70)
            with self.step('start the official service'):
                self.serve()
            self.verify(manifest, returning=True)
            if phase in CHANGED:
                self.host.sql(f'DROP DATABASE IF EXISTS {RETAINED_DATABASES[self.name]}_promoted')
            self.finish('rolled back')
            return True
        except (Failed, Refused, checks.CheckFailed, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            text = str(error) if isinstance(error, (Failed, Refused, checks.CheckFailed)) else type(error).__name__
            if self.journal['phase'] == 'settled':
                self.untidy(text)
                return False
            with contextlib.suppress(Failed):
                self.resume_backups()
            self.receipt('rollback incomplete', int(time.time()) - self.journal['started'], text)
            say(f'\nNOT FINISHED: {text}. {self.name} stays closed to visitors. Nothing is lost: '
                + (f'the snapshot {self.journal["snapshot"][:8]} is off-site' if 'snapshot' in self.journal else 'its data was not touched')
                + '. Run `terrace-promote recover` to try again.')
            return False

    def untidy(self, text):
        say(f'\nThe {self.name} outcome is final ({self.journal["outcome"]}), but tidying up stopped: {text}. '
            'Run `terrace-promote recover` to finish it.')

    def tidied(self, work):
        try:
            work()
            return True
        except (Failed, OSError, subprocess.SubprocessError) as error:
            self.untidy(str(error) if isinstance(error, Failed) else type(error).__name__)
            return False

    def recover(self):
        """Finish what an interrupted attempt left behind."""
        self.journal = json.loads(self.journal_path.read_text())
        self.name = self.journal['service']
        self.abort.unlink(missing_ok=True)
        target = Path(self.journal['target'])
        say(f'An earlier promotion of {self.name} stopped at "{self.journal["phase"]}".')
        if self.journal['phase'] == 'settled':
            return self.tidied(self.settle)
        if self.journal['phase'] == 'committing' and PROFILE.resolve() == target == CURRENT.resolve():
            # Every check had passed. Only the last step is open.
            try:
                self.pause_backups()
                self.issue_pass()
                with self.step('confirm the new build and finish'):
                    self.serve()
                    self.verify(self.manifest(target))
                    self.boot_default(target)
            except (Failed, Refused, checks.CheckFailed) as error:
                return self.go_back(str(error))
            return self.tidied(lambda: self.finish('promoted'))
        return self.go_back('the attempt was interrupted')


# Command line

def exclusive(root=Path('/')):
    """One promotion at a time, and no deployment through terrace-production meanwhile."""
    held = []
    for path in [root / 'run/terrace-promote.lock', *([DEPLOY_LOCK] if DEPLOY_LOCK.parent.is_dir() else [])]:
        lock = open(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), 'w')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused('another promotion or deployment is running (`terrace-promote status`)') from None
        held.append(lock)
    return held


def load_evidence(path):
    try:
        body = Path(path).read_bytes()
        value = json.loads(body)
        assert value['schema'] == 1 and value['kind'] == 'nix-promotion-evidence'
        return value, hashlib.sha256(body).hexdigest()
    except (OSError, ValueError, KeyError, AssertionError, TypeError):
        raise Refused('the evidence file cannot be read; make it with tools/nix-promotion-evidence') from None


def work(config, args):
    """The part that runs in its own unit, so a lost connection does not stop it."""
    locks = exclusive()
    promotion = Promotion(config, args.service)
    try:
        if promotion.journal_path.exists():
            if args.dry_run:
                raise Refused('an earlier attempt is unfinished; run `terrace-promote recover` first')
            done = promotion.recover()
            say('\nThe earlier attempt is settled. Nothing new was started.' if done else '')
            return 3 if done else 2
        if args.service == 'recover':
            say('No attempt is unfinished.')
            return 0
        promotion.abort.unlink(missing_ok=True)
        promotion.target = Path(args.system).resolve()
        promotion.bindings = args.bindings
        promotion.evidence, promotion.evidence_hash = load_evidence(args.evidence)
        if not re.fullmatch(r'/nix/store/[a-z0-9]{32}-[A-Za-z0-9+._?=-]+', str(promotion.target)):
            raise Refused('--system must name a system in /nix/store')
        say(f'Checking whether {args.service} can be promoted:')
        refused = promotion.preconditions()
        if not refused:
            promotion.plan()
        if args.dry_run or refused:
            say(f'\n{f"{refused} check(s) refuse this promotion." if refused else "Every check passed."} Nothing was changed.')
            return 1 if refused else 0
        say(f'\nPromoting {args.service}:')
        try:
            promotion.promote()
        except (Failed, Refused, checks.CheckFailed, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            text = str(error) if isinstance(error, (Failed, Refused, checks.CheckFailed)) else type(error).__name__
            if not promotion.journal:
                say(f'\nStopped before any change: {text}.')
                return 1
            if promotion.journal['phase'] == 'settled':
                promotion.untidy(text)
                return 2
            if not promotion.go_back(text):
                return 2
            say(f'\nROLLED BACK: the official {args.service} is running again with its data. Reason: {text}.')
            return 1
        say(f'\nPROMOTED: {args.service} now runs the Nix build.')
        return 0
    finally:
        for lock in locks:
            lock.close()


def follow(arguments):
    """Start the work in its own unit and show its log."""
    if subprocess.run(['systemctl', 'is-active', '--quiet', UNIT]).returncode == 0:
        raise Refused('another promotion is running (`terrace-promote status`)')
    log = Path('/var/lib/terrace-promotion/last.log')
    log.parent.mkdir(mode=0o711, exist_ok=True)
    log.write_text('')
    log.chmod(0o600)
    result = log.with_name('last.exit')
    result.unlink(missing_ok=True)
    started = subprocess.run(['systemd-run', '--quiet', '--collect', '--unit', UNIT, '--description', 'Terrace promotion',
                              '--property=KillMode=control-group', f'--property=StandardOutput=append:{log}',
                              f'--property=StandardError=append:{log}', '--setenv=PATH=' + os.environ['PATH'],
                              '--setenv=HOME=/root', '--setenv=TERRACE_PROMOTE_WORKER=1', sys.executable, '-B', *sys.argv[:2], *arguments]).returncode
    if started:
        raise Refused('another promotion is running (`terrace-promote status`)')
    try:
        with log.open() as source:
            while True:
                running = subprocess.run(['systemctl', 'is-active', '--quiet', UNIT]).returncode == 0
                if text := source.read():
                    print(text, end='', flush=True)
                if not running:
                    print(source.read(), end='', flush=True)
                    break
                time.sleep(0.5)
    except KeyboardInterrupt:
        print('\nStill running on the host. `terrace-promote status` shows it, `terrace-promote abort` stops it and goes back.')
        return 4
    if not result.exists():
        print('\nThe promotion was interrupted. The service may be closed. Run `terrace-promote recover` now.')
        return 2
    return int(result.read_text())


def status(state=Path('/var/lib/terrace-promotion')):
    running = subprocess.run(['systemctl', 'is-active', '--quiet', UNIT]).returncode == 0
    say('A promotion is running.' if running else 'No promotion is running.')
    if (state / 'journal.json').exists():
        journal = json.loads((state / 'journal.json').read_text())
        say(f'{journal["service"]}: at "{journal["phase"]}".' + ('' if running else ' It is unfinished. Regular backups may be paused. Run `terrace-promote recover`.'))
    receipts = sorted((state / 'receipts').glob('*.json')) if (state / 'receipts').is_dir() else []
    for path in receipts[-3:]:
        value = json.loads(path.read_text())
        say(f'{path.name}: {value["outcome"]}, closed to visitors for {value["closedSeconds"]} s')
    return 0


def main(argv):
    config = json.loads(Path(argv[0]).read_text())
    parser = argparse.ArgumentParser(prog='terrace-promote', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('service', choices=[*UNITS, 'bindings', 'status', 'abort', 'recover'], metavar='SERVICE')
    parser.add_argument('--system')
    parser.add_argument('--evidence')
    parser.add_argument('--bindings')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv[1:])
    if args.service in UNITS and not (args.system and args.evidence):
        parser.error('a promotion needs --system and --evidence')
    if os.geteuid():
        raise Refused('run this command as root')
    if os.environ.get('TERRACE_PROMOTE_WORKER'):
        code = 2
        try:
            code = work(config, args)
        except Refused as error:
            unfinished = Path('/var/lib/terrace-promotion/journal.json').exists()
            code = 2 if unfinished else 1
            say(f'Refused: {error}. ' + ('An earlier attempt is still unfinished.' if unfinished else 'Nothing was changed.'))
        Path('/var/lib/terrace-promotion/last.exit').write_text(str(code))
        return code
    if args.service == 'status':
        return status()
    if args.service == 'abort':
        if subprocess.run(['systemctl', 'is-active', '--quiet', UNIT]).returncode:
            raise Refused('no promotion is running')
        Path('/run/terrace-promote-abort').touch()
        say('Asked the running promotion to stop and go back. Follow it with `terrace-promote status`.')
        return 0
    if args.service == 'bindings':
        if not args.system:
            parser.error('bindings needs --system')
        return subprocess.run([str(Path(args.system).resolve() / 'sw/bin/terrace-windmill-bindings'), 'propose']).returncode
    if args.dry_run:
        # Reads only, so it needs no unit, log or result file.
        return work(config, args)
    return follow(argv[1:])


if __name__ == '__main__':
    os.umask(0o077)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (Refused, checks.CheckFailed) as error:
        print(f'Refused: {error}. Nothing was changed.', file=sys.stderr)
        raise SystemExit(1) from None
