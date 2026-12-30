"""terrace-promote's order, refusals and way back, on a pretend host."""
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
for directory in ('platform/nix-promotion', 'platform/nix-migration', 'platform/windmill'):
    sys.path.insert(0, str(ROOT / directory))
import checks  # noqa: E402
import promote  # noqa: E402


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


DAY = 86400
evidence_tool = load('nix_promotion_evidence', 'tools/nix-promotion-evidence')


class FakeHost:
    """Records commands and keeps the little state that the program reads back."""

    def __init__(self, test, name):
        self.test, self.abort, self.deadline, self.commands = test, None, None, []
        self.name, self.database = name, promote.RETAINED_DATABASES[name]
        self.running_jobs, self.created = '0', '2999-01-01T00:00:00Z'
        self.databases = {'postgres': 'x', self.database: 'live'}
        self.units, self.kept, self.break_at, self.alert, self.failed = set(promote.UNITS[name]['active']), [], None, '', ''
        # Windmill's queue, live and as the snapshot has it, and what ran: a worker takes every job it can.
        self.queue, self.saved, self.ran = {}, {}, []
        # Finished jobs by the time they ended, and Windmill's cleanup: the clock moves on while the service is closed.
        self.now, self.finished, self.saved_finished = 10**9, {}, {}
        self.setting, self.setting_after, self.lose = '', '', set()

    def keep_seconds(self):
        return int(self.setting) if self.setting else 30 * DAY

    def clean_up(self):
        if self.keep_seconds() > 0:
            self.finished = {job: end for job, end in self.finished.items() if end > self.now - self.keep_seconds()}

    def digest(self, query):
        found = {sign: float(value.replace('infinity', 'inf')) for sign, value in re.findall("completed_at (>|<=) '([^']*)'", query)}
        floor, cutoff = found.get('>', float('-inf')), found['<=']
        return repr(sorted((job, end) for job, end in self.finished.items() if floor < end <= cutoff))

    def work(self):
        """A worker runs whatever carries a tag that it serves. A run stays in `ran` across a restore."""
        for job in [job for job, tag in self.queue.items() if tag == 'bash']:
            del self.queue[job]
            self.ran.append(job)

    def left(self, timeout):
        return timeout

    def run(self, *command, timeout=30, data=None, check=True, source=None, env=None):
        line = ' '.join(command)
        self.commands.append(line)
        if self.break_at and self.break_at in line:
            kind, self.break_at = self.error, None
            raise kind('broken on purpose')
        text = ''
        if 'monitor' in line:
            text = self.alert
        elif 'list-units' in command:
            text = self.failed
        elif command[0] == 'systemctl' and command[1] == 'start':
            unit = command[2].removesuffix('.service')
            if not self.test.promotion.gate_file('block').exists() or unit not in promote.UNITS[self.name]['start']:
                self.units.add(unit)
                if unit == promote.SERVER and self.test.current == self.test.new:
                    self.now += 200
                    self.setting = self.setting_after or self.setting
                    self.clean_up()
                    self.finished = {job: end for job, end in self.finished.items() if job not in self.lose}
                if unit == promote.WORKER:
                    self.work()
            if unit == 'terrace-backup':
                self.saved, self.saved_finished = dict(self.queue), dict(self.finished)
                self.kept.append({'id': f'{len(self.kept)}' * 8, 'time': len(self.kept), 'tags': []})
        elif command[0] == 'systemctl' and command[1] == 'stop':
            self.units -= {unit.removesuffix('.service') for unit in command[2:]}
        elif 'snapshots' in command:
            text = json.dumps(self.kept)
        elif 'tag' in command:
            self.kept[-1].update(id='c' * 64, tags=[promote.HOLD_TAG])
        elif command[0] == 'terrace-backup-restore':
            self.test.staged()
        elif line.endswith('switch-to-configuration test'):
            self.test.current = Path(line.split('/bin/')[0])
        elif command[0] == 'nix-env':
            self.test.profile = Path(command[-1])
        elif 'pg_restore' in command:
            assert self.database not in self.databases
            self.databases[self.database] = 'snapshot'
            self.queue, self.finished = dict(self.saved), dict(self.saved_finished)
        elif command[0] == 'cp':
            subprocess.run(['cp', '-R', *command[2:]], check=True)
        return text if check else (0, text)

    def sql(self, query, database='postgres', timeout=60):
        self.commands.append('sql ' + query)
        if query == 'SELECT datname FROM pg_database':
            return '\n'.join(self.databases)
        if query.startswith('ALTER DATABASE'):
            _, _, old, _, _, new = query.split()
            self.databases[new] = self.databases.pop(old)
        elif query.startswith('DROP DATABASE'):
            self.databases.pop(query.split()[-1], None)
        elif "name='retention_period_secs'" in query:
            return self.setting
        elif 'max(completed_at)' in query:
            return str(max(self.finished.values(), default='-infinity'))
        elif query.startswith('SELECT (now() - interval '):
            return str(self.now - int(re.search("'(-?[0-9]+) seconds'", query)[1]))
        elif query.startswith('SELECT count(*)||') and 'v2_job_completed' in query:
            return self.digest(query)
        elif query.startswith('SELECT count(*)||'):
            return self.test.digest
        elif 'SET tag = ' + repr(promote.HELD_JOB) in query:
            waiting = [job for job, tag in self.queue.items() if not tag.startswith(promote.HELD_JOB)]
            self.queue.update({job: promote.HELD_JOB + self.queue[job] for job in waiting})
            return str(len(waiting))
        elif 'SET tag = substr' in query:
            self.queue = {job: tag.removeprefix(promote.HELD_JOB) for job, tag in self.queue.items()}
            if promote.WORKER in self.units:
                self.work()
        elif 'v2_job_queue' in query:
            return self.running_jobs
        return '-infinity'

    def state(self, unit):
        return 'active' if unit.removesuffix('.service') in self.units else 'inactive'


class PromotionTest(unittest.TestCase):
    service = 'windmill'

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.old, self.new = self.root / 'old', self.root / 'new'
        for system, runtime in [(self.old, 'official'), (self.new, 'nix')]:
            (system / 'etc/terrace').mkdir(parents=True)
            (system / 'etc/terrace/promotion.json').write_text(json.dumps({'schema': 1, 'hostName': 'here', 'services': {self.service: {
                'runtime': runtime, 'hostname': 'x.invalid', 'port': 1, 'inputs': '/var/lib/terrace-windmill-inputs',
                'artifacts': ['/nix/store/x'], 'fixed': '', 'image': 'x', 'containers': []}}}))
        self.current = self.profile = self.old
        self.digest = '1:' + 'a' * 32
        for path in ('var/lib/terrace-promotion-gate/hold', 'var/lib/terrace-promotion-gate/block', 'var/lib/terrace-promotion-gate/pass', 'var/lib/terrace-windmill',
                     'var/lib/terrace-windmill-inputs', 'run', 'var/lib/terrace-promotion'):
            (self.root / path).mkdir(parents=True)
        (self.root / 'var/lib/terrace-windmill/migrated-image').write_text('official')
        self.functional = []
        self.promotion = self.again()
        for target, value in [(promote.checks, 'functional')]:
            patch = mock.patch.object(target, value, side_effect=self.check)
            patch.start()
            self.addCleanup(patch.stop)
        test = self

        class Link:
            def __init__(self, name):
                self.name = name

            def resolve(self):
                return getattr(test, self.name)
        for name in ('current', 'profile'):
            patch = mock.patch.object(promote, name.upper(), Link(name))
            patch.start()
            self.addCleanup(patch.stop)
        real = subprocess.run
        patch = mock.patch.object(promote.subprocess, 'run', side_effect=lambda command, **kw: real(['true']) if command[0] == 'sync' else real(command, **kw))
        patch.start()
        self.addCleanup(patch.stop)
        self.out = contextlib.redirect_stdout(io.StringIO())
        self.text = self.out.__enter__()
        self.addCleanup(self.out.__exit__, None, None, None)

    def again(self, host=None):
        """A new process: nothing remembered but what is on disk."""
        config = {'backupTarget': 'offsite', 'deadlineMinutes': 5, 'gateMaxAgeDays': 7, 'extraChecks': ['/site-check'], 'monitor': ['monitor'], 'backupPaths': [],
                  'services': {self.service: {'hostname': 'x.invalid', 'inputs': '/var/lib/terrace-windmill-inputs'}}}
        promotion = promote.Promotion(config, self.service, host or FakeHost(self, self.service), self.root)
        promotion.target, promotion.bindings, promotion.evidence_hash = self.new, 'd' * 64, 'e' * 64
        self.promotion = promotion
        return promotion

    def check(self, name, _config, service):
        # The service only gets checked while visitors are kept out or before anything started.
        # The real gateway answers 503 without a pass that is valid now.
        if self.promotion.gate_file('hold').exists() and not (self.promotion.gate / 'pass' / (checks.PASS or 'none')).exists():
            raise checks.CheckFailed('closed')
        self.functional.append((service['runtime'], self.promotion.gate_file('hold').exists()))

    def staged(self):
        files = self.promotion.staging / 'files/var/lib'
        (files / 'terrace-backup/dumps/postgresql').mkdir(parents=True)
        (files / 'terrace-backup/dumps/postgresql/terrace_windmill.dump').write_text('dump')
        (files / 'terrace-backup/dumps/created-at').write_text(self.promotion.host.created + '\n')
        for name in ('terrace-windmill', 'terrace-windmill-inputs'):
            (files / name).mkdir()
        (files / 'terrace-windmill/migrated-image').write_text('official')
        (files / 'terrace-windmill-inputs/subjects.proposed.json').write_text('proposed')
        (self.promotion.staging / 'reconciliation.txt').write_text('OK\nRECONCILIATION OK\n')

    def attempt(self):
        """What `work` does with a failure."""
        try:
            self.promotion.promote()
            return 'promoted'
        except (promote.Failed, checks.CheckFailed) as error:
            if not self.promotion.journal:
                return 'untouched'
            return 'rolled back' if self.promotion.go_back(str(error)) else 'incomplete'

    def is_open(self):
        return not list((self.root / 'var/lib/terrace-promotion-gate/pass').iterdir()) and not any((self.root / 'var/lib/terrace-promotion-gate').rglob(self.service))

    def assert_official(self):
        host = self.promotion.host
        self.assertEqual((self.current, self.profile), (self.old, self.old))
        self.assertTrue(self.is_open())
        self.assertFalse(self.promotion.staging.exists())
        self.assertFalse(self.promotion.journal_path.exists())
        self.assertNotIn('terrace_windmill_promoted', host.databases)
        self.assertEqual((self.root / 'var/lib/terrace-windmill/migrated-image').read_text(), 'official')
        self.assertTrue(set(promote.UNITS[self.service]['active']) <= host.units)

    def test_success_in_order(self):
        self.assertEqual(self.attempt(), 'promoted')
        self.assertEqual((self.current, self.profile), (self.new, self.new))
        self.assertTrue(self.is_open())
        self.assertFalse(self.promotion.staging.exists())
        lines = self.promotion.host.commands
        order = [next(i for i, line in enumerate(lines) if text in line) for text in
                 ['podman load', 'stop podman-terrace-windmill-server', 'start terrace-backup', '--add rollback-hold', 'terrace-backup-restore',
                  'switch-to-configuration test', 'start terrace-windmill-migrate', 'approve ' + 'd' * 64, 'start podman-terrace-windmill-server',
                  '/site-check', 'nix-env', 'switch-to-configuration boot']]
        self.assertEqual(order, sorted(order))
        self.assertEqual(self.functional, [('official', False), ('nix', True)])
        self.assertEqual(self.promotion.host.databases['terrace_windmill'], 'live')

    def test_failure_before_the_outage_touches_nothing(self):
        self.promotion.host.break_at, self.promotion.host.error = 'podman load', promote.Failed
        self.assertEqual(self.attempt(), 'untouched')
        self.assertFalse(any('stop' in line for line in self.promotion.host.commands))

    def test_failure_before_the_switch_keeps_the_live_data(self):
        for step in ('start terrace-backup', 'terrace-backup-restore'):
            with self.subTest(step):
                self.promotion = self.again()
                self.promotion.host.break_at, self.promotion.host.error = step, promote.Failed
                self.assertEqual(self.attempt(), 'rolled back')
                self.assert_official()
                self.assertEqual(self.promotion.host.databases['terrace_windmill'], 'live')

    def test_failure_after_the_switch_restores_the_snapshot(self):
        for step in ('switch-to-configuration test', 'start terrace-windmill-migrate', 'approve', 'start podman-terrace-windmill-worker', '/site-check', 'nix-env'):
            with self.subTest(step):
                self.promotion = self.again()
                host = self.promotion.host
                host.break_at, host.error = step, promote.Failed
                self.assertEqual(self.attempt(), 'rolled back')
                self.assert_official()
                self.assertEqual(host.databases['terrace_windmill'], 'snapshot')
                lines = host.commands
                ended = next(i for i, line in enumerate(lines) if 'end-sessions' in line)
                restored = next(i for i, line in enumerate(lines) if 'pg_restore' in line)
                started = max(i for i, line in enumerate(lines) if line == 'systemctl start podman-terrace-windmill-server.service')
                self.assertTrue(restored < ended < started)

    def test_way_back_forgets_the_approved_bindings(self):
        inputs = self.root / 'var/lib/terrace-windmill-inputs'
        (inputs / 'subjects.json').write_text('approved during the attempt')
        self.promotion.host.break_at, self.promotion.host.error = '/site-check', promote.Failed
        self.assertEqual(self.attempt(), 'rolled back')
        self.assertFalse((inputs / 'subjects.json').exists())
        self.assertEqual((inputs / 'subjects.proposed.json').read_text(), 'proposed')

    def test_killed_anywhere_then_recovered(self):
        class Killed(BaseException):
            pass
        steps = ['stop podman-terrace-windmill-server', 'start terrace-backup', '--add rollback-hold', 'terrace-backup-restore',
                 'switch-to-configuration test', 'start terrace-windmill-migrate', 'approve', '/site-check', 'nix-env']
        for step in steps:
            with self.subTest(step):
                promotion = self.again()
                promotion.host.break_at, promotion.host.error = step, Killed
                with self.assertRaises(Killed):
                    promotion.promote()
                self.assertFalse(self.is_open())
                self.assertTrue(self.again(promotion.host).recover())
                self.assert_official()

    def test_way_back_killed_anywhere_then_repeated(self):
        class Killed(BaseException):
            pass
        for step in ['pg_restore', 'end-sessions', 'sql DROP', 'cp --archive', 'sql ALTER', 'start podman-terrace-windmill-server']:
            with self.subTest(step):
                promotion = self.again()
                host = promotion.host
                host.break_at, host.error = '/site-check', promote.Failed
                with self.assertRaises(promote.Failed):
                    promotion.promote()
                real = host.sql

                def sql(query, *args, **kwargs):
                    if host.break_at and host.break_at in 'sql ' + query:
                        host.break_at = None
                        raise Killed()
                    return real(query, *args, **kwargs)
                host.sql = sql
                host.break_at, host.error = step, Killed
                with self.assertRaises(Killed):
                    promotion.go_back('test')
                self.assertFalse(self.is_open())
                self.assertTrue(self.again(host).recover())
                self.assert_official()
                self.assertEqual(host.databases['terrace_windmill'], 'snapshot')

    def test_killed_while_tidying_up_does_not_undo(self):
        real = self.promotion.discard_staging
        calls = []

        def discard():
            calls.append(1)
            if len(calls) == 2:
                raise KeyboardInterrupt
            real()
        self.promotion.discard_staging = discard
        with self.assertRaises(KeyboardInterrupt):
            self.promotion.promote()
        host = self.promotion.host
        count = len(host.commands)
        self.assertTrue(self.again(host).recover())
        self.assertEqual((self.current, self.profile, host.databases['terrace_windmill']), (self.new, self.new, 'live'))
        # Only the release of held jobs is repeated, which changes nothing the second time.
        self.assertEqual(len(host.commands), count + 1)
        self.assertIn('SET tag = substr', host.commands[-1])

    def test_interrupted_after_every_check_finishes_forward(self):
        host = self.promotion.host
        host.break_at, host.error = 'switch-to-configuration boot', KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.promotion.promote()
        checks.PASS = ''
        self.assertTrue(self.again(host).recover())
        self.assertEqual((self.current, self.profile), (self.new, self.new))
        self.assertTrue(self.is_open())

    def test_changed_data_goes_back(self):
        real = self.promotion.serve

        def serve():
            real()
            if self.current == self.new:
                self.digest = '2:' + 'b' * 32
        self.promotion.serve = serve
        restore = self.promotion.restore_database

        def restored():
            restore()
            self.digest = '1:' + 'a' * 32
        self.promotion.restore_database = restored
        self.assertEqual(self.attempt(), 'rolled back')
        self.assertIn('stored data changed', self.promotion.journal['reason'])

    def finished_jobs(self):
        """One job a day, one that reaches 30 days while the service is closed, and one from just now."""
        host = self.promotion.host
        host.finished = {f'day {day}': host.now - day * DAY for day in range(1, 30)}
        host.finished |= {'expiring': host.now - 30 * DAY + 100, 'new': host.now - 1}
        return host

    def test_jobs_that_windmill_cleans_up_are_no_lost_data(self):
        host = self.finished_jobs()
        self.assertEqual(self.attempt(), 'promoted', self.text.getvalue())
        self.assertNotIn('expiring', host.finished)
        self.assertEqual(len(host.finished), 30)

    def test_a_shorter_limit_of_the_new_system_is_no_lost_data(self):
        for how in ('setting', 'manifest'):
            with self.subTest(how):
                self.current = self.profile = self.old
                self.promotion = self.again()
                host = self.finished_jobs()
                host.setting_after = str(7 * DAY)
                if how == 'manifest':
                    self.keep_days(7)
                else:
                    host.setting = str(7 * DAY)
                self.assertEqual(self.attempt(), 'promoted')
                self.assertEqual(set(host.finished), {'new', *(f'day {day}' for day in range(1, 7))})

    def keep_days(self, days):
        path = self.new / 'etc/terrace/promotion.json'
        value = json.loads(path.read_text())
        value['services'][self.service]['jobRetentionDays'] = days
        path.write_text(json.dumps(value))

    def test_job_lost_inside_the_limit_goes_back(self):
        for days, lost in [(30, 'new'), (30, 'day 29'), (7, 'day 6')]:
            with self.subTest(lost):
                self.promotion = self.again()
                host = self.finished_jobs()
                self.keep_days(days)
                host.setting_after = str(days * DAY)
                every, host.lose = dict(host.finished), {lost}
                self.assertEqual(self.attempt(), 'rolled back')
                self.assertIn('stored data changed: jobs', self.text.getvalue())
                # Also the jobs that were about to expire are back.
                self.assertEqual(host.finished, every)
                self.assert_official()

    def test_way_back_needs_every_job_also_the_expiring_ones(self):
        host = self.finished_jobs()
        host.break_at, host.error = '/site-check', promote.Failed
        with self.assertRaises(promote.Failed):
            self.promotion.promote()
        del host.saved_finished['expiring']
        self.assertFalse(self.promotion.go_back('test'))
        self.assertIn('stored data changed: expiringJobs', self.text.getvalue())
        self.assertFalse(self.is_open())

    def test_journal_of_an_earlier_version_can_go_back(self):
        """After the switch the command can be newer than the one that wrote the journal."""
        (self.root / 'var/lib/vaultwarden').mkdir(parents=True)
        (self.root / 'var/lib/vaultwarden/rsa_key.pem').write_text('key')
        for service, cutoff in [('windmill', str(10**9)), ('documenso', None), ('vaultwarden', None)]:
            with self.subTest(service):
                promotion = promote.Promotion(self.promotion.config, service, FakeHost(self, service), self.root)
                values = promotion.witness({'cutoff': cutoff or ''})['values']
                old = {name: value for name, value in values.items() if name not in promote.EXPIRING}
                promotion.journal = {'witness': {'cutoff': cutoff, 'values': old}}
                promotion.same_data(restored=True)
                old['people'] = 'other'
                with self.assertRaisesRegex(promote.Failed, 'stored data changed: people'):
                    promotion.same_data(restored=True)

    def test_without_a_limit_every_job_is_compared(self):
        host = self.finished_jobs()
        host.setting = '0'
        host.finished['ancient'] = host.now - 1000 * DAY
        host.lose = {'ancient'}
        self.assertEqual(self.attempt(), 'rolled back')
        host.lose = set()
        self.assertEqual(self.attempt(), 'promoted')

    def test_failed_way_back_stays_closed_and_can_repeat(self):
        host = self.promotion.host
        host.break_at, host.error = '/site-check', promote.Failed
        with mock.patch.object(self.promotion, 'restore_database', side_effect=promote.Failed('disk full')):
            self.assertEqual(self.attempt(), 'incomplete')
        self.assertFalse(self.is_open())
        self.assertIn('NOT FINISHED: disk full', self.text.getvalue())
        self.assertTrue(self.again(host).recover())
        self.assert_official()

    def test_snapshot_from_before_the_closing_is_not_used(self):
        self.promotion.host.created = '2026-01-01T00:00:00Z'
        self.assertEqual(self.attempt(), 'rolled back')
        self.assertIn('older than the closing', self.promotion.journal['reason'])
        self.assertEqual(self.promotion.host.databases['terrace_windmill'], 'live')

    def test_one_dropped_connection_while_listing_is_retried(self):
        host = self.promotion.host
        host.break_at, host.error = 'snapshots --json', promote.Failed
        with mock.patch.object(promote.time, 'sleep'):
            self.assertEqual(self.attempt(), 'promoted')

    def test_regular_backups_pause_and_resume(self):
        host = self.promotion.host
        host.units |= {'terrace-backup.timer'}
        self.assertEqual(self.attempt(), 'promoted')
        stopped = next(i for i, line in enumerate(host.commands) if line.startswith('systemctl stop terrace-backup.timer'))
        self.assertLess(stopped, host.commands.index('systemctl stop podman-terrace-windmill-server.service'))
        self.assertEqual(host.commands[-2], 'systemctl start terrace-backup.timer')

    def test_another_red_unit_does_not_keep_the_official_service_closed(self):
        host = self.promotion.host
        host.break_at, host.error = 'start terrace-backup', promote.Failed
        host.alert, host.failed = 'opened failed-units unit_failed\n', 'terrace-backup.service loaded failed failed Backup\n'
        self.assertEqual(self.attempt(), 'rolled back')
        self.assert_official()
        self.assertIn('needs attention: failed-units', self.text.getvalue())
        host.failed = 'terrace-windmill-migrate.service loaded failed failed Migrate\n'
        with self.assertRaisesRegex(promote.Failed, 'terrace-windmill-migrate'):
            self.promotion.own_health()

    def test_copy_damaged_by_a_power_loss_is_fetched_again(self):
        host = self.promotion.host
        host.break_at, host.error = '/site-check', KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.promotion.promote()
        self.promotion.dump().write_text('')
        self.assertTrue(self.again(host).recover())
        self.assertEqual(sum(line.startswith('terrace-backup-restore') for line in host.commands), 2)
        self.assertIn(f'--snapshot {"c" * 64}', ' '.join(host.commands))
        self.assert_official()

    def test_time_limit_while_tidying_up_does_not_undo(self):
        real = self.promotion.discard_staging

        def discard():
            if self.promotion.journal['phase'] == 'settled':
                self.assertIsNone(self.promotion.host.deadline)
                raise OSError('disk')
            real()
        self.promotion.discard_staging = discard
        with self.assertRaises(OSError):
            self.promotion.promote()
        self.assertEqual(self.promotion.journal['phase'], 'settled')
        self.assertTrue(self.is_open())
        self.assertTrue(self.again(self.promotion.host).recover())
        self.assertEqual(self.current, self.new)

    def test_failure_while_tidying_up_after_recovery_does_not_undo(self):
        host = self.promotion.host
        host.break_at, host.error = 'switch-to-configuration boot', KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.promotion.promote()
        promotion = self.again(host)
        with mock.patch.object(promotion, 'resume_backups', side_effect=promote.Failed('slow')):
            self.assertFalse(promotion.recover())
        self.assertEqual(self.current, self.new)
        self.assertTrue(self.is_open())
        self.assertIn('outcome is final (promoted)', self.text.getvalue())
        self.assertTrue(self.again(host).recover())

    def test_running_jobs_finish_first(self):
        host = self.promotion.host
        host.running_jobs = '1'
        with mock.patch.object(promote.time, 'sleep'), mock.patch.object(promote.time, 'monotonic', side_effect=iter(range(0, 10**6, 20)).__next__):
            self.assertEqual(self.attempt(), 'untouched')
        self.assertFalse(any('stop' in line for line in host.commands))

    def test_queued_job_runs_once_when_promoted(self):
        host = self.promotion.host
        host.queue = {'due': 'bash'}
        self.assertEqual(self.attempt(), 'promoted')
        self.assertEqual((host.ran, host.queue), (['due'], {}))
        lines = host.commands
        held = next(i for i, line in enumerate(lines) if "SET tag = 'terrace-held:'" in line)
        released = next(i for i, line in enumerate(lines) if 'SET tag = substr(tag, 14)' in line)
        self.assertLess(held, lines.index('systemctl stop podman-terrace-windmill-worker.service'))
        self.assertLess(lines.index(f'{self.new}/bin/switch-to-configuration boot'), released)

    def test_job_added_before_the_server_stops_is_held(self):
        host = self.promotion.host
        host.queue = {'due': 'bash'}
        stop = self.promotion.stop

        def late():
            # The server adds one more job after the first hold, just before it stops.
            host.queue['late'] = 'bash'
            stop()
        self.promotion.stop = late
        host.break_at, host.error = '/site-check', promote.Failed
        with mock.patch.object(self.promotion, 'restore_database', side_effect=promote.Failed('disk full')):
            self.assertEqual(self.attempt(), 'incomplete')
        self.assertEqual((host.ran, host.saved), ([], {'due': 'terrace-held:bash', 'late': 'terrace-held:bash'}))
        self.assertEqual(self.promotion.journal['heldJobs'], 2)
        self.assertTrue(self.again(host).recover())
        self.assertEqual(sorted(host.ran), ['due', 'late'])

    def test_jobs_are_released_after_tidying_up(self):
        host = self.promotion.host
        host.units |= {'terrace-backup.timer'}
        self.assertEqual(self.attempt(), 'promoted')
        resumed = host.commands.index('systemctl start terrace-backup.timer')
        self.assertIn('SET tag = substr', host.commands[resumed + 1])

    def test_queued_job_runs_once_across_every_way_back(self):
        for step in ('start terrace-backup', 'terrace-backup-restore', 'switch-to-configuration test', 'start terrace-windmill-migrate',
                     'start podman-terrace-windmill-worker', '/site-check', 'nix-env'):
            with self.subTest(step):
                self.current = self.profile = self.old
                self.promotion = self.again()
                host = self.promotion.host
                host.queue = {'due': 'bash'}
                host.break_at, host.error = step, promote.Failed
                self.assertEqual(self.attempt(), 'rolled back')
                self.assert_official()
                self.assertEqual((host.ran, host.queue), (['due'], {}))

    def test_queued_job_stays_held_while_unfinished(self):
        host = self.promotion.host
        host.queue = {'due': 'bash'}
        host.break_at, host.error = '/site-check', promote.Failed
        with mock.patch.object(self.promotion, 'restore_database', side_effect=promote.Failed('disk full')):
            self.assertEqual(self.attempt(), 'incomplete')
        self.assertEqual((host.ran, host.queue), ([], {'due': 'terrace-held:bash'}))
        self.assertTrue(self.again(host).recover())
        self.assertEqual(host.ran, ['due'])

    def test_job_taken_while_being_held_is_waited_for(self):
        host = self.promotion.host
        host.queue, host.units = {'due': 'bash'}, set()
        answers = iter(['0', '1', '0', '0'])
        with mock.patch.object(self.promotion, 'running_jobs', side_effect=lambda: next(answers)), mock.patch.object(promote.time, 'sleep'):
            self.assertEqual(self.promotion.drain(60, hold=True), 1)
        changes = [line.split('SET tag = ')[1][:6] for line in host.commands if 'SET tag = ' in line]
        self.assertEqual(changes, ["'terra", 'substr', "'terra"])

    def test_alert_goes_back(self):
        host = self.promotion.host
        real = host.run

        def run(*command, **kwargs):
            host.alert = 'opened failed-units unit_failed\n' if self.current == self.new else ''
            return real(*command, **kwargs)
        host.run = run
        with mock.patch.object(promote.time, 'sleep'), mock.patch.object(promote.time, 'monotonic', side_effect=iter(range(0, 10**6, 20)).__next__):
            self.assertEqual(self.attempt(), 'rolled back')
        self.assertIn('failed-units', self.promotion.journal['reason'])

    def test_system_with_another_change_is_refused(self):
        for system in (self.old, self.new):
            (system / 'etc/systemd/system').mkdir(parents=True)
            (system / 'kernel-params').write_text('quiet')
            (system / 'etc/systemd/system/nginx.service').write_text(f'ExecStart=nginx -c /nix/store/{system.name[0] * 32}-nginx.conf\n')
            (system / 'etc/nginx').mkdir()
            (system / 'etc/nginx/nginx.conf').write_text('http {\n\tserver {\n\t\tserver_name x.invalid ;\n\t\troot %s;\n\t}\n\tserver {\n\t\tserver_name other.invalid ;\n\t}\n}\n' % system)
            (system / 'activate').write_text("systemConfig='/nix/store/%s-nixos-system-here'\nusers /nix/store/%s-users.json\n" % (system.name[0] * 32, 'a' * 32))
            (system / 'etc/systemd/system/podman-terrace-windmill-server.service').write_text(str(system))
        with mock.patch.object(self.promotion, 'part', return_value='same'), mock.patch.object(promote.socket, 'gethostname', return_value='here'):
            self.assertIn('only windmill changes (4 files in /etc)', self.promotion.check_system())
            (self.new / 'etc/systemd/system/sshd.service').write_text('other')
            with self.assertRaisesRegex(promote.Refused, 'sshd.service'):
                self.promotion.check_system()
            (self.new / 'etc/systemd/system/sshd.service').unlink()
            for name, old, new, message in [('etc/nginx/nginx.conf', 'other.invalid ;', 'other.invalid ;\n\t\treturn 200;', 'gateway'),
                                            ('etc/nginx/nginx.conf', '\n}\n', '\n\tinclude more;\n}\n', 'gateway'),
                                            ('etc/systemd/system/nginx.service', 'nginx -c', 'other -c', 'gateway'),
                                            ('activate', 'a' * 32, 'b' * 32, 'users')]:
                with self.subTest(name):
                    path = self.new / name
                    text = path.read_text()
                    path.write_text(text.replace(old, new))
                    with self.assertRaisesRegex(promote.Refused, message):
                        self.promotion.check_system()
                    path.write_text(text)
            (self.new / 'etc/sudoers').write_text('someone')
            with self.assertRaisesRegex(promote.Refused, 'sudoers'):
                self.promotion.check_system()

    def test_gate_and_artifact(self):
        today = promote.datetime.datetime.now(promote.datetime.timezone.utc).date()
        row = {'artifacts': [{'path': '/nix/store/x', 'narHash': 'sha256:1'}], 'gate': {'passed': True, 'evaluated': str(today), 'subject': {}}}
        self.promotion.evidence = {'services': {'windmill': row}, 'rehearsal': {'complete': True, 'target': 'external', 'runId': '0' * 32}}
        self.promotion.check_gate()
        for change in ({'passed': False}, {'evaluated': str(today - promote.datetime.timedelta(days=8))}, {'evaluated': str(today + promote.datetime.timedelta(days=1))}):
            with mock.patch.dict(row['gate'], change), self.assertRaises(promote.Refused):
                self.promotion.check_gate()
        host = self.promotion.host
        host.run = lambda *command, **kw: (0, '') if '--verify-path' in command else 'sha256:1'
        self.promotion.check_artifact()
        with mock.patch.dict(row['artifacts'][0], narHash='sha256:2'), self.assertRaisesRegex(promote.Refused, 'differs'):
            self.promotion.check_artifact()
        with mock.patch.dict(row['artifacts'][0], path='/nix/store/y'), self.assertRaisesRegex(promote.Refused, 'not the artifact'):
            self.promotion.check_artifact()
        with mock.patch.dict(self.promotion.evidence['rehearsal'], target='guest'), self.assertRaisesRegex(promote.Refused, 'cloud'):
            self.promotion.check_artifact()

    def test_vaultwarden_gate_needs_its_web_vault_verdict(self):
        today = str(promote.datetime.datetime.now(promote.datetime.timezone.utc).date())
        verdict = {'passed': True, 'evaluated': today, 'subject': {'webvault': {'storePath': '/nix/store/w'}}}
        self.promotion.name = 'vaultwarden'
        self.promotion.evidence = {'services': {'vaultwarden': {'gate': verdict}}}
        manifest = {'services': {'vaultwarden': {'artifacts': ['/nix/store/w']}}}
        with mock.patch.object(self.promotion, 'manifest', return_value=manifest):
            self.promotion.check_gate()
            for subject, message in [({}, 'no web vault verdict'), ({'webvault': {'storePath': '/nix/store/other'}}, 'another web vault')]:
                with self.subTest(message), mock.patch.dict(verdict, subject=subject), self.assertRaisesRegex(promote.Refused, message):
                    self.promotion.check_gate()


class HostTest(unittest.TestCase):
    def test_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            abort = Path(directory) / 'abort'
            host = promote.Host(abort)
            self.assertEqual(host.run('cat', data='x'), 'x')
            with self.assertRaisesRegex(promote.Failed, 'too long'):
                host.run('sleep', '30', timeout=0.1)
            host.deadline = time.monotonic() + 0.3
            with self.assertRaisesRegex(promote.Failed, 'time limit'):
                host.run('sleep', '30')
            host.deadline = time.monotonic() - 1
            with self.assertRaisesRegex(promote.Failed, 'time limit'):
                host.run('true')
            host.deadline = None
            abort.touch()
            with self.assertRaisesRegex(promote.Failed, 'on request'):
                host.run('sleep', '30')

    def test_stopping_a_command_stops_what_it_started(self):
        with tempfile.TemporaryDirectory() as directory:
            late = Path(directory) / 'late'
            with self.assertRaisesRegex(promote.Failed, 'too long'):
                promote.Host(None).run('sh', '-c', f'(sleep 2; touch {late}) & wait', timeout=0.6)
            time.sleep(2.5)
            self.assertFalse(late.exists())
            cleaned = Path(directory) / 'cleaned'
            with self.assertRaisesRegex(promote.Failed, 'too long'):
                promote.Host(None).run('bash', '-c', f'trap "sleep 1; touch {cleaned}" EXIT; trap "exit 1" TERM; sleep 30 & wait', timeout=0.6)
            self.assertTrue(cleaned.exists())

    def test_failure_shows_no_output(self):
        with self.assertRaises(promote.Failed) as caught:
            promote.Host(None).run('sh', '-c', 'echo private; echo private >&2; exit 1')
        self.assertNotIn('private\n', str(caught.exception))


class AccountTest(unittest.TestCase):
    def test_file_must_be_private_and_complete(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'account.json'
            path.write_text(json.dumps({'username': 'a', 'password': 'b', 'email': 'c'}))
            owner = path.stat().st_uid
            path.chmod(0o644)
            with self.assertRaises(checks.CheckFailed):
                checks.canary(path, owner)
            path.chmod(0o400)
            self.assertEqual(checks.canary(path, owner)['email'], 'c')
            path.chmod(0o600)
            path.write_text('{}')
            path.chmod(0o400)
            with self.assertRaises(checks.CheckFailed):
                checks.canary(path, owner)


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.image = self.root / 'image'
        self.image.write_text('image')
        self.run_directory = self.root / 'run'
        (self.run_directory / 'evidence').mkdir(parents=True)
        self.receipt = {'complete': True, 'target': 'external', 'runId': '1' * 32, 'steps': 46}
        paths = {name: ['/nix/store/' + 'a' * 32 + '-' + name] for name in evidence_tool.NAMES}
        self.result = {'target': 'external', 'candidates': paths}
        verdict = {'passed': True, 'evaluated': '2026-12-26', 'subject': {'archiveSha256': hashlib.sha256(b'image').hexdigest()}, 'scopes': {}}
        self.gates = {'documenso': verdict, 'windmill': dict(verdict), 'service': {
            'vaultwarden': {**verdict, 'subject': {'closureRootId': 'x'}},
            'webvault': {**verdict, 'evaluated': '2026-12-25', 'subject': {'closureRootId': 'y', 'storePath': paths['vaultwarden'][0]}}}}

    def make(self, *extra):
        (self.run_directory / 'receipt.json').write_text(json.dumps(self.receipt))
        (self.run_directory / 'evidence/scenario-result.json').write_text(json.dumps(self.result))
        for name, value in self.gates.items():
            (self.root / name).write_text(json.dumps(value))
        output = self.root / 'evidence.json'
        real = open
        with mock.patch.object(evidence_tool.os.path, 'exists', return_value=True), \
                mock.patch.object(evidence_tool, 'output', return_value='sha256:nar'), \
                mock.patch('builtins.open', side_effect=lambda path, *a, **k: real(self.image if str(path).startswith('/nix/store/') else path, *a, **k)), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
            code = evidence_tool.main(['--rehearsal', str(self.run_directory), '--documenso-gate', str(self.root / 'documenso'), '--windmill-gate',
                                       str(self.root / 'windmill'), '--service-scan', str(self.root / 'service'), '--output', str(output), *extra])
        return code, errors.getvalue(), output

    def test_complete(self):
        code, _, output = self.make()
        self.assertEqual(code, 0)
        value, _ = promote.load_evidence(output)
        self.assertEqual(value['services']['windmill']['artifacts'][0]['narHash'], 'sha256:nar')
        gate = value['services']['vaultwarden']['gate']
        self.assertEqual((gate['evaluated'], gate['subject']['webvault']['closureRootId']), ('2026-12-25', 'y'))

    def test_rejections(self):
        for change, message in [(lambda: self.receipt.update(complete=False), 'did not complete'),
                                (lambda: self.result.pop('candidates'), 'recorded no artifacts'),
                                (lambda: self.gates['windmill'].update(subject={'archiveSha256': 'other'}), 'another windmill image'),
                                (lambda: self.gates['service']['vaultwarden'].update(passed=False), 'did not pass for vaultwarden'),
                                (lambda: self.gates['service']['webvault'].update(passed=False), 'did not pass for the Vaultwarden web vault'),
                                (lambda: self.gates['service'].pop('webvault'), 'no web vault verdict'),
                                (lambda: self.gates['service']['webvault'].update(subject={'storePath': 'other'}), 'another web vault')]:
            with self.subTest(message):
                self.setUp()
                change()
                code, errors, output = self.make()
                self.assertEqual((code, output.exists()), (1, False))
                self.assertIn(message, errors)


if __name__ == '__main__':
    unittest.main()
