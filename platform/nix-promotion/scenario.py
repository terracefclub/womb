# Follows retained.py in the test script.
import contextlib
import json
import re
import shlex
import time

INPUTS = '/var/lib/terrace-gateway-test'
ESCROW = '/var/lib/promotion-escrow'
STATE = '/var/lib/terrace-promotion'
CA = '/etc/terrace-test-ca.pem'
HOSTS = {'vaultwarden': 'vault.terrace.invalid', 'documenso': 'documents.terrace.invalid', 'windmill': 'windmill.terrace.invalid'}
# A page that each service answers itself, without a redirect.
PAGES = {'vaultwarden': '/', 'documenso': '/api/health', 'windmill': '/api/version'}
ACTIVE = {'vaultwarden': ['vaultwarden'], 'documenso': ['terrace-documenso'],
          'windmill': ['podman-terrace-windmill-server', 'podman-terrace-windmill-worker']}
timings: dict[str, float] = {}


@contextlib.contextmanager
def timed(name):
    before = time.monotonic()
    with subtest(name):
        yield
    timings[name] = round(time.monotonic() - before, 1)


def sql(query, database):
    return production.succeed('runuser -u postgres -- psql -XAtqw -v ON_ERROR_STOP=1 -d ' + database + ' -c ' + shlex.quote(query), timeout=60).strip()


def witness(service):
    return {name: sql(digest_query(bounded(rows, cutoff, floor, until)), RETAINED_DATABASES[service]) for name, rows in RETAINED[service].items() if name not in EXPIRING}


def system():
    return production.succeed('readlink -f /run/current-system').strip()


def boot_default():
    return production.succeed('readlink -f /nix/var/nix/profiles/system').strip()


def visit(service):
    return visitor.succeed("curl --cacert " + CA + " --silent --max-time 10 -o /dev/null -w '%{http_code}' https://" + HOSTS[service] + PAGES[service]).strip()


def local(service):
    return production.succeed("curl --cacert " + CA + " --silent --max-time 10 -o /dev/null -w '%{http_code}' -H 'X-Terrace-Promotion: ../hold/" + service +
                              "' https://" + HOSTS[service] + PAGES[service]).strip()


def session():
    return production.succeed('python3 -B /etc/promotion-people/people.py session', timeout=60).strip()


def manifest(path):
    return json.loads(production.succeed('cat ' + path + '/etc/terrace/promotion.json'))['services']


def evidence(name='evidence', change=None):
    """What tools/nix-promotion-evidence writes, for artifacts that this guest has. Its rehearsal is invented."""
    wanted = manifest(SYSTEMS['windmill'])
    services = {}
    for service, row in wanted.items():
        rows = [{'path': path, 'narHash': production.succeed('nix-store --query --hash ' + path).strip()} for path in row['artifacts']]
        if service == 'vaultwarden':
            subject = {'webvault': {'storePath': rows[0]['path']}}
        else:
            subject = {'archiveSha256': production.succeed('sha256sum ' + rows[0]['path'], timeout=120).split()[0]}
        services[service] = {'artifacts': rows, 'gate': {'passed': True, 'evaluated': production.succeed('date -u +%F').strip(), 'subject': subject}}
    value = {'schema': 1, 'kind': 'nix-promotion-evidence', 'services': services,
             'rehearsal': {'runId': '0' * 32, 'complete': True, 'target': 'external', 'steps': 46}}
    if change:
        change(value)
    production.succeed('cat >/root/' + name + '.json <<"END"\n' + json.dumps(value) + '\nEND')
    return '/root/' + name + '.json'


def command(service, *extra, target=None, proof='/root/evidence.json', program='terrace-promote'):
    parts = [program, service, '--system', target or SYSTEMS[service], '--evidence', proof, *extra]
    if service == 'windmill' and bindings:
        parts += ['--bindings', bindings]
    return ' '.join(parts)


def promote(service, expected, *extra, **options):
    code, output = production.execute(command(service, *extra, **options) + ' 2>&1', timeout=2400)
    print(output)
    # The output is for a terminal, so it names no person and no secret.
    assert '@' not in output and all(secret not in output for secret in secrets), 'private data in the output'
    assert code == expected, 'exit ' + str(code)
    return output


def receipt():
    path = production.succeed('ls -1 ' + STATE + '/receipts/*.json | tail -n 1').strip()
    return json.loads(production.succeed('cat ' + path))


def settled(service, runtime):
    """The service is open, on the wanted build, and no copy of the data or gate is left."""
    assert manifest('/run/current-system')[service]['runtime'] == runtime and system() == boot_default()
    for name in ACTIVE[service]:
        production.succeed('systemctl is-active --quiet ' + name + '.service')
    assert visit(service) == '200'
    production.succeed(f'test ! -e {STATE}/staging && test ! -e {STATE}/journal.json')
    production.succeed('test -z "$(find /var/lib/terrace-promotion-gate -type f)"')
    assert sql("SELECT count(*) FROM pg_database WHERE datname LIKE '%_promoted'", 'postgres') == '0'
    assert sql("SELECT count(*) FROM v2_job_queue WHERE tag LIKE 'terrace-held:%'", 'terrace_windmill') == '0', 'a job is still held'
    assert production.succeed('systemctl list-units --state=failed --plain --no-legend').strip() == ''


def fingerprint():
    """Everything a dry run could have touched."""
    units = production.succeed("systemctl list-units --type=service --state=active --plain --no-legend | awk '{print $1}' | "
                               "grep -E '^(vaultwarden|terrace-|podman-|keycloak|nginx|postgresql)' | "
                               'xargs systemctl show --property=Id,InvocationID,ActiveEnterTimestampMonotonic')
    # The log and exit code of the last run may change. They are no state of a service.
    files = production.succeed("find /var/lib/terrace-promotion /var/lib/terrace-promotion-gate /var/lib/vaultwarden /var/lib/terrace-vaultwarden "
                               '/var/lib/terrace-documenso /var/lib/terrace-windmill /var/lib/terrace-*-inputs /var/lib/terrace-backup/status '
                               "/var/lib/terrace-monitor /etc/terrace ! -path '/var/lib/terrace-promotion' ! -name last.log ! -name last.exit -printf '%p %s %T@ %m %U\\n' 2>/dev/null | sort || true")
    data = {service: witness(service) for service in RETAINED}
    sessions = [sql('SELECT count(*) FROM "Session"', 'terrace_documenso'), sql('SELECT count(*) FROM token', 'terrace_windmill'),
                sql('SELECT count(*) FROM devices', 'terrace_vaultwarden'), sql('SELECT count(*) FROM folders', 'terrace_vaultwarden')]
    snapshots = production.succeed('terrace-backup restic offsite --no-lock snapshots --json | jq -r ".[].id"')
    return units, files, data, sessions, snapshots, system(), boot_default(), production.succeed('podman images --quiet --no-trunc | sort')


def fail_after_checks(service):
    production.succeed('touch /run/promotion-test-fail-' + service)


def in_background(line, name):
    # The driver's shell stops at the first failure, so the exit code is kept with `||`.
    production.execute(f'(code=0; {line} >/root/{name}.log 2>&1 || code=$?; echo $code >/root/{name}.exit) >/dev/null 2>&1 &')


def clean(service):
    """Nothing that the new build stored is left: the check adds a table and a file before it fails."""
    assert sql("SELECT coalesce(to_regclass('public.promotion_marker')::text, 'none')", RETAINED_DATABASES[service]) == 'none'
    production.succeed('test -z "$(find /var/lib/vaultwarden /var/lib/terrace-documenso /var/lib/terrace-windmill -name promotion-marker)"')
    if service == 'documenso':
        assert sql('SELECT string_agg(name, \',\') FROM "Folder"', 'terrace_documenso') == 'Kept folder'


def forced_failure(service):
    """The new build works and has stored data when the last check fails."""
    before, expected = system(), witness(service)
    fail_after_checks(service)
    # On a busy host another step can fail first. Going back must be right after any failure, but only the
    # last check leaves data to remove, so the case is repeated until that check was the cause.
    for attempt in range(4):
        with timed(service + ': promotion with a failing check goes back by itself'):
            output = promote(service, 1)
        result = receipt()
        assert 'ROLLED BACK' in output and result['outcome'] == 'rolled back'
        clean(service)
        assert system() == before and witness(service) == expected
        intended = 'site-check failed' in result['reason']
        if not intended:
            print('OTHER FAILURE ' + service + ' ' + result['reason'])
            production.succeed('systemctl start terrace-backup.service', timeout=600)
        settled(service, 'official')
        if intended:
            break
        if service == 'windmill':
            # The attempt may have ended the kept session, and the next one must have a session to end.
            production.succeed('python3 -B /etc/promotion-people/people.py session-again', timeout=60)
            assert session() == '200'
    else:
        raise AssertionError('the last check was never reached')
    production.succeed('rm /run/promotion-test-fail-' + service)


def killed(service, crash=False):
    """Kill the command, or the whole machine, while the system is switching."""
    before, expected = system(), witness(service)
    production.succeed('rm -f /run/promotion-test-switching /root/killed.exit; touch /run/promotion-test-slow')
    with timed(service + (': machine lost' if crash else ': command killed') + ' during the switch'):
        in_background(command(service), 'killed')
        production.wait_until_succeeds('test -e /run/promotion-test-switching || test -s /root/killed.exit', timeout=900)
        production.succeed('test ! -s /root/killed.exit || { cat /root/killed.log; false; }')
        assert visit(service) == '503', 'the service is not closed'
        assert local(service) == '503', 'another program on the host reaches the closed service'
        others = [visit(other) for other in HOSTS if other != service]
        if crash:
            production.crash()
            production.start()
            production.wait_for_unit('multi-user.target')
            production.wait_for_open_port(443)
            production.wait_until_succeeds('curl --cacert ' + CA + ' --fail --silent https://identity.terrace.invalid/realms/terrace >/dev/null', timeout=300)
        else:
            production.succeed('systemctl kill --signal=KILL terrace-promote-run.service')
            production.wait_until_succeeds('test -e /root/killed.exit', timeout=30)
            assert production.succeed('cat /root/killed.exit').strip() == '2'
            production.succeed('grep -q "terrace-promote recover" /root/killed.log')
            assert others == ['200', '200']
        assert visit(service) == '503', 'an interrupted promotion opened the service'
        for name in ACTIVE[service]:
            production.fail('systemctl is-active --quiet ' + name + '.service')
        production.succeed('rm -f /run/promotion-test-slow')
    if crash:
        # The other services came back with the machine, before this one is settled.
        for other in HOSTS:
            if other != service:
                for name in ACTIVE[other]:
                    production.wait_until_succeeds('systemctl is-active --quiet ' + name + '.service', timeout=600)
    assert 'unfinished' in promote(service, 1, '--dry-run')
    with timed(service + ': the same command again puts the official service back'):
        output = promote(service, 3)
    assert 'Nothing new was started' in output and receipt()['outcome'] == 'rolled back'
    assert system() == before and witness(service) == expected
    settled(service, 'official')


def short_limit():
    """The installed command with the shortest time limit that the module allows."""
    production.succeed('wrapper=$(readlink -f $(command -v terrace-promote)); settings=$(grep -o "/nix/store/[^ ]*-terrace-promote.json" $wrapper); '
                       'jq ".deadlineMinutes = 5" $settings >/root/short.json; sed "s|$settings|/root/short.json|" $wrapper >/root/terrace-promote-short; '
                       'chmod 0700 /root/terrace-promote-short; grep -q /root/short.json /root/terrace-promote-short')
    return '/root/terrace-promote-short'


def runs(name):
    return int(production.succeed('grep -cx ' + name + ' /root/job-runs || true').strip())


def queued_job_runs_once():
    """A job that is queued at the snapshot and due while closed runs once, although the queue is restored.

    It also shows the wait for a running job, which the service stays open for."""
    running = ('test "$(runuser -u postgres -- psql -XAtq -d terrace_windmill -c '
               "'SELECT count(*) FROM v2_job_queue WHERE running')" + '" = 1')
    production.succeed('touch /root/job-runs; systemd-run --quiet --unit=promotion-jobs python3 -B /etc/promotion-jobs.py')
    production.wait_for_open_port(18950)
    before, expected = system(), witness('windmill')
    fail_after_checks('windmill')
    production.succeed('rm -f /root/queued.exit /run/promotion-test-release /run/promotion-test-at-failure')
    in_background(command('windmill'), 'queued')
    # Not earlier: the first test record of the promotion needs the only worker. The promotion is
    # frozen while the blocking job starts, so it cannot reach the wait before that.
    production.wait_until_succeeds('grep -qF "... load the new image" /root/queued.log || test -e /root/queued.exit', timeout=900)
    production.succeed('systemctl kill --signal=STOP terrace-promote-run.service')
    production.succeed('python3 -B /etc/promotion-people/people.py job blocker 0 wait', timeout=60)
    production.wait_until_succeeds(running, timeout=120)
    production.succeed('systemctl kill --signal=CONT terrace-promote-run.service')
    production.wait_until_succeeds('grep -qF "... wait until no Windmill job is running" /root/queued.log', timeout=900)
    production.sleep(20)
    production.fail('grep -qF "... pause the regular backups" /root/queued.log')
    assert visit('windmill') == '200', 'closed while a job runs'
    production.succeed(running)
    # Due after the closing, and long before the new worker is up.
    production.succeed('python3 -B /etc/promotion-people/people.py job queued 60', timeout=60)
    production.succeed('touch /run/promotion-test-release')
    production.wait_until_succeeds('test -s /root/queued.exit', timeout=2400)
    print(production.succeed('cat /root/queued.log'))
    assert production.succeed('cat /root/queued.exit').strip() == '1'
    result = receipt()
    assert result['outcome'] == 'rolled back' and 'site-check failed' in result['reason'], result['reason']
    assert result['heldJobs'] >= 1
    seen = production.succeed('cat /run/promotion-test-at-failure')
    print(seen)
    at_failure = seen.split('\n')
    assert 'blocker' in at_failure, 'the blocking job did not finish'
    assert 'queued' not in at_failure, 'the new build ran the queued job'
    assert any(line.startswith('held ') and int(line.split()[1]) >= 1 for line in at_failure), 'the job was not due yet'
    production.wait_until_succeeds('grep -qx queued /root/job-runs', timeout=300)
    production.sleep(60)
    assert (runs('blocker'), runs('queued')) == (1, 1), 'a job ran twice'
    assert system() == before and witness('windmill') == expected
    clean('windmill')
    settled('windmill', 'official')
    production.succeed('rm /run/promotion-test-fail-windmill; systemctl stop promotion-jobs.service')


def aged(name, count, age):
    """Copies of a finished job with its log, `age` old. `n` counts them."""
    moment = 'now() - ' + age
    for table, key, changes in [('v2_job', 'id', "'created_at', " + moment), ('v2_job_completed', 'id', "'started_at', " + moment + ", 'completed_at', " + moment),
                                ('job_logs', 'job_id', "'created_at', " + moment)]:
        sql(f"INSERT INTO {table} SELECT r.* FROM {table} t CROSS JOIN generate_series(1, {count}) n CROSS JOIN LATERAL jsonb_populate_record(t, "
            f"jsonb_build_object('{key}', md5('{name}' || n)::uuid, {changes})) r WHERE t.{key} = (SELECT j.id FROM v2_job j JOIN v2_job_completed USING (id) "
            f"JOIN job_logs l ON l.job_id = j.id WHERE j.parent_job IS NULL AND j.created_at > '{floor}' ORDER BY j.created_at LIMIT 1)", 'terrace_windmill')


def left(name, count):
    """How many of these jobs, their results and their logs are still stored."""
    ids = f"(SELECT md5('{name}' || n)::uuid FROM generate_series(1, {count}) n)"
    return [int(sql(f'SELECT count(*) FROM {table} WHERE {key} IN {ids}', 'terrace_windmill'))
            for table, key in [('v2_job', 'id'), ('v2_job_completed', 'id'), ('job_logs', 'job_id')]]


def success(service):
    expected = witness(service)
    with timed(service + ': promotion'):
        output = promote(service, 0)
    result = receipt()
    assert 'PROMOTED' in output and result['outcome'] == 'promoted' and result['target'] == SYSTEMS[service]
    print('CLOSED ' + service + ' ' + str(result['closedSeconds']) + ' s; ' + json.dumps(result['steps']))
    assert system() == SYSTEMS[service] and witness(service) == expected
    settled(service, 'nix')
    assert 'already runs the Nix build' in promote(service, 1, '--dry-run')


start_all()
for machine in [production, store, visitor]:
    machine.wait_for_unit('multi-user.target')
store.wait_for_unit('sshd.service')
bindings = ''
# The jobs between them must always stay. Older ones are counted by themselves.
floor = cutoff = until = '-infinity'

with timed('stand-in production: official services with synthetic data'):
    production.wait_until_succeeds('curl --cacert ' + CA + ' --fail --silent https://identity.terrace.invalid/realms/terrace >/dev/null', timeout=400)
    production.succeed('SSL_CERT_FILE=' + CA + ' python3 /etc/gateway-protocol.py seed', timeout=120)
    production.succeed(f'chmod 0600 {INPUTS}/keycloak.env && truncate -s 0 {INPUTS}/keycloak.env && chmod 0400 {INPUTS}/keycloak.env')
    production.succeed('touch /var/lib/promotion-adopted')
    production.succeed('systemctl start terrace-documenso-migrate.service terrace-windmill-migrate.service terrace-vaultwarden-migrate.service', timeout=1200)
    production.succeed('systemctl start terrace-documenso-bootstrap.service', timeout=300)
    production.succeed('systemctl start terrace-documenso.service vaultwarden.service podman-terrace-windmill-server.service podman-terrace-windmill-worker.service', timeout=1200)
    production.succeed('systemctl start terrace-vaultwarden-bootstrap.service', timeout=200)
    users = json.loads(production.succeed('cat ' + INPUTS + '/windmill-browser.json'))['users']
    secrets = [user['password'] for user in users]
    production.succeed('install -d -m 0700 /var/lib/terrace-promotion-inputs && jq \'.users[] | select(.username == "local-member")\' ' + INPUTS +
                       '/windmill-browser.json >/var/lib/terrace-promotion-inputs/account.json && chmod 0400 /var/lib/terrace-promotion-inputs/account.json')
    production.succeed('python3 -B /etc/promotion-people/people.py seed', timeout=180)
    assert session() == '200'
    production.succeed('nix-env --profile /nix/var/nix/profiles/system --set $(readlink -f /run/current-system)')
    production.succeed('systemctl stop documenso-test-mailpit.service')
    cutoff = sql("SELECT coalesce(max(completed_at)::text, '-infinity') FROM v2_job_completed", 'terrace_windmill')
    floor, until = [sql(f"SELECT (now() {change} interval '1 day')::text", 'terrace_windmill') for change in '-+']

with timed('off-site target and a first verified backup'):
    production.succeed(f"install -d -m 0700 {ESCROW} && ssh-keygen -q -t ed25519 -N '' -f {ESCROW}/id_ed25519 && chmod 0400 {ESCROW}/id_ed25519")
    production.succeed(f'umask 077; head -c 32 /dev/urandom | base64 >{ESCROW}/repository-password; chmod 0400 {ESCROW}/repository-password')
    public = production.succeed('cat ' + ESCROW + '/id_ed25519.pub').strip()
    store.succeed('install -d -o restic -g users -m 0700 /home/restic/.ssh && echo ' + shlex.quote(public) + ' >/home/restic/.ssh/authorized_keys && chown restic:users /home/restic/.ssh/authorized_keys')
    host_key = ' '.join(store.succeed('cat /etc/ssh/ssh_host_ed25519_key.pub').split()[:2])
    production.succeed('echo ' + shlex.quote('store ' + host_key) + ' >' + ESCROW + '/known_hosts')
    production.succeed('terrace-backup init offsite', timeout=60)
    evidence()
    assert 'stale, failed or unverified' in promote('vaultwarden', 1, '--dry-run')
    production.succeed('systemctl start terrace-backup.service && systemctl start terrace-backup-check.service', timeout=600)

with timed('dry run: every check passes and nothing changes'):
    before = fingerprint()
    output = promote('vaultwarden', 0, '--dry-run')
    assert 'Every check passed. Nothing was changed.' in output and 'REFUSE' not in output
    after = fingerprint()
    for old, new in zip(before, after):
        assert old == new, 'the dry run changed something'

with timed('refusals, each before any change'):
    before = fingerprint()
    assert 'wrong vaultwarden' in promote('documenso', 1)
    other = evidence('other-artifact', lambda value: value['services']['vaultwarden']['artifacts'][0].update(narHash='sha256:' + '0' * 52))
    assert 'differs from the rehearsed one' in promote('vaultwarden', 1, proof=other)
    failed = evidence('failed-gate', lambda value: value['services']['vaultwarden']['gate'].update(passed=False))
    assert 'release gate did not pass' in promote('vaultwarden', 1, proof=failed)
    old_scan = evidence('old-gate', lambda value: value['services']['vaultwarden']['gate'].update(evaluated='2026-01-01'))
    assert 'scan again' in promote('vaultwarden', 1, proof=old_scan)
    no_cloud = evidence('no-cloud', lambda value: value['rehearsal'].update(target='guest'))
    assert 'did not finish on a cloud host' in promote('vaultwarden', 1, proof=no_cloud)
    production.succeed('systemd-run --quiet --unit=terrace-switch sleep 600')
    assert 'terrace-switch is running' in promote('vaultwarden', 1)
    production.succeed('systemctl stop terrace-switch.service')
    for old, new in zip(before, fingerprint()):
        assert old == new, 'a refused promotion changed something'

with timed('vaultwarden: a backup that fails after closing leaves the official service open'):
    before, expected = system(), witness('vaultwarden')
    # The repository can be read, so every precondition passes. It cannot be written.
    store.succeed('chmod 0500 /home/restic/repository/locks')
    output = promote('vaultwarden', 1)
    store.succeed('chmod 0700 /home/restic/repository/locks')
    assert 'ROLLED BACK' in output and 'needs attention: unit/failed-units' in output
    assert system() == before and witness('vaultwarden') == expected and visit('vaultwarden') == '200'
    assert 'stale, failed or unverified' in promote('vaultwarden', 1, '--dry-run')
    production.succeed('systemctl start terrace-backup.service', timeout=600)
    settled('vaultwarden', 'official')

killed('vaultwarden', crash=True)
forced_failure('vaultwarden')
with timed('vaultwarden: a damaged local copy is fetched again for the way back'):
    before, expected = system(), witness('vaultwarden')
    production.succeed('touch /run/promotion-test-fail-vaultwarden /run/promotion-test-damage')
    output = promote('vaultwarden', 1)
    assert 'the local copy is damaged; fetching the snapshot again' in output, output
    assert receipt()['outcome'] == 'rolled back'
    clean('vaultwarden')
    assert system() == before and witness('vaultwarden') == expected
    settled('vaultwarden', 'official')
    production.succeed('rm /run/promotion-test-fail-vaultwarden')
with timed('vaultwarden: the time limit goes back'):
    before, expected = system(), witness('vaultwarden')
    limited = short_limit()
    production.succeed('touch /run/promotion-test-hang')
    promote('vaultwarden', 1, program=limited)
    result = receipt()
    assert result['outcome'] == 'rolled back' and result['reason'] == 'the time limit passed', result['reason']
    assert result['closedSeconds'] >= 300
    # The probe removes its file when it starts to hang, so the limit cut off a switch that hung.
    production.succeed('test ! -e /run/promotion-test-hang')
    assert system() == before and witness('vaultwarden') == expected
    settled('vaultwarden', 'official')
with timed('vaultwarden: a way back that fails stays closed, and recover finishes it'):
    production.succeed('touch /run/promotion-test-fail-vaultwarden /run/promotion-test-fail-always')
    assert 'NOT FINISHED' in promote('vaultwarden', 2)
    assert visit('vaultwarden') == '503' and local('vaultwarden') == '503'
    production.succeed('rm /run/promotion-test-fail-vaultwarden /run/promotion-test-fail-always')
    code, output = production.execute('terrace-promote recover 2>&1', timeout=1200)
    print(output)
    assert code == 3 and receipt()['outcome'] == 'rolled back'
    clean('vaultwarden')
    settled('vaultwarden', 'official')
success('vaultwarden')

with subtest('refused: a system that changes something else as well'):
    assert 'unrelated-change.service' in promote('documenso', 1, target=SYSTEMS['wider'])
killed('documenso')
forced_failure('documenso')
with timed('documenso: abort goes back'):
    production.succeed('rm -f /run/promotion-test-switching; touch /run/promotion-test-slow')
    in_background(command('documenso'), 'abort')
    production.wait_until_succeeds('test -e /run/promotion-test-switching', timeout=900)
    production.succeed('rm /run/promotion-test-slow; terrace-promote abort')
    production.wait_until_succeeds('test -e /root/abort.exit', timeout=900)
    assert production.succeed('cat /root/abort.exit').strip() == '1' and receipt()['reason'] == 'stopped on request'
    # An activation that outlived the abort would switch again within its minute.
    production.sleep(60)
    settled('documenso', 'official')
success('documenso')

with timed('windmill: refused while Python 3.13 is stored'):
    # The official build stores this by itself when it is installed.
    assert 'Python 3.13 stored' in promote('windmill', 1, '--dry-run')
    # What the owner does in the instance settings.
    sql("UPDATE global_settings SET value='\"3.12\"' WHERE name='instance_python_version'", 'terrace_windmill')
    assert 'terrace-promote bindings' in promote('windmill', 1, '--dry-run')
    proposal = production.succeed('terrace-promote bindings --system ' + SYSTEMS['windmill'], timeout=60)
    bindings = proposal.split()[-1]
    assert re.fullmatch('[0-9a-f]{64}', bindings) and ' 0 with a changed subject' in proposal, proposal
    sql("INSERT INTO script (workspace_id, hash, path, summary, description, content, created_by, language, lock) "
        "VALUES ('terrace', 1, 'f/synthetic/locked', '', '', 'def main(): pass', 'synthetic', 'python3', '# py: 3.13')", 'terrace_windmill')
    assert '1 Windmill script(s) are locked' in promote('windmill', 1, '--dry-run')
    sql("DELETE FROM script WHERE path='f/synthetic/locked'", 'terrace_windmill')
    assert 'Every check passed' in promote('windmill', 0, '--dry-run')

assert session() == '200'
killed('windmill')
# The way back ends every session, also after an interruption.
assert session() == '401'
production.succeed('python3 -B /etc/promotion-people/people.py session-again', timeout=60)
assert session() == '200'
# The first attempt fails for another reason after it ended the session, so the case is repeated.
production.succeed('touch /run/promotion-test-fail-once-windmill')
forced_failure('windmill')
production.fail('test -e /run/promotion-test-fail-once-windmill')
with subtest('windmill: a session that the promotion ended stays ended after going back'):
    assert session() == '401'
    # The approval went back too, so the next attempt ends sessions again.
    production.fail('test -e /var/lib/terrace-windmill-inputs/subjects.json')
with timed('windmill: a migration that fails after changing the database goes back'):
    before, expected = system(), witness('windmill')
    ledger = sql('SELECT max(version) FROM _sqlx_migrations', 'terrace_windmill')
    production.succeed('touch /run/promotion-test-fail-migration')
    promote('windmill', 1)
    result = receipt()
    assert result['outcome'] == 'rolled back' and 'start terrace-windmill-migrate' in result['reason'], result['reason']
    assert int(production.succeed('cat /run/promotion-test-migrated')) > int(ledger)
    assert sql('SELECT max(version) FROM _sqlx_migrations', 'terrace_windmill') == ledger
    assert system() == before and witness('windmill') == expected
    settled('windmill', 'official')
    production.succeed('rm /run/promotion-test-fail-migration')
with timed('windmill: a queued job runs once across a rollback'):
    queued_job_runs_once()
with timed('windmill: a job lost inside the new limit goes back, with every older job'):
    # Every ten seconds one of `month` reaches the official build's 30 days. The new build deletes `days` as well.
    aged('month', 360, "(interval '30 days' - n * interval '10 seconds')")
    aged('days', 5, "(interval '7 days' + n * interval '1 day')")
    aged('week', 5, "n * interval '1 day'")
    # Every 30 seconds one of these reaches the new limit, also between the closing and the comparison.
    aged('brink', 60, "(interval '7 days' - n * interval '30 seconds')")
    production.sleep(30)
    assert left('days', 5) == left('week', 5) == [5, 5, 5] and left('brink', 60) == [60, 60, 60] and 300 < left('month', 360)[1] < 360
    output = promote('windmill', 0, '--dry-run')
    assert re.search(r'keeps finished Windmill jobs for 7 days\. 3[0-9][0-9] older', output) and re.search(r'[34][0-9][0-9] finished Windmill job\(s\) reach', output)
    before, expected = system(), witness('windmill')
    production.succeed('touch /run/promotion-test-await-cleanup /run/promotion-test-lose-job')
    promote('windmill', 1)
    assert receipt()['outcome'] == 'rolled back' and receipt()['reason'] == 'stored data changed: jobs', receipt()['reason']
    production.succeed('test ! -e /run/promotion-test-lose-job')
    assert left('days', 5) == left('week', 5) == [5, 5, 5] and left('brink', 60) == [60, 60, 60] and left('month', 360)[1] > 0
    assert system() == before and witness('windmill') == expected
    settled('windmill', 'official')
# The new build deletes jobs by age, and a variable at its end date, while the service is closed. That is no lost data.
# The probe brings the end of `ending` forward to that moment.
sql("INSERT INTO variable (workspace_id, path, value, is_secret, description, expires_at) VALUES ('terrace', 'f/synthetic/ending', 'x', false, '', now() + interval '20 minutes'), "
    "('terrace', 'f/synthetic/lasting', 'x', false, '', now() + interval '1 year')", 'terrace_windmill')
production.succeed('touch /run/promotion-test-await-cleanup')
success('windmill')
with subtest('windmill: finished jobs, results and logs are kept for seven days'):
    production.succeed('test ! -e /run/promotion-test-await-cleanup')
    assert sql("SELECT value FROM global_settings WHERE name='retention_period_secs'", 'terrace_windmill') == '604800'
    assert left('month', 360) == left('days', 5) == [0, 0, 0] and left('week', 5) == [5, 5, 5]
    # Some left shows that others reached the limit after the closing, not before.
    assert 0 < left('brink', 60)[1] < 60
    assert sql("SELECT string_agg(path, ',') FROM variable WHERE expires_at IS NOT NULL", 'terrace_windmill') == 'f/synthetic/lasting'
with subtest('all three services run the Nix builds'):
    assert {row['runtime'] for row in manifest('/run/current-system').values()} == {'nix'}
    for service in HOSTS:
        assert visit(service) == '200'
print('PROMOTION TIMINGS ' + json.dumps(timings))
