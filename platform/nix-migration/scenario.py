# Runs outside the Nix store under the independent host deadline and cgroup.
# Guest output that can carry credentials stays in private guest files.
import contextlib
import datetime
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import tempfile
import time
from typing import Any

run = Path(os.environ['TERRACE_REHEARSAL_RUN_DIR']).resolve(strict=True)
assert run.name == 'run-' + RUN_ID and run.stat().st_mode & 0o077 == 0
assert not str(run).startswith('/nix/store/')
assert client.out_dir.resolve() == run / 'evidence'

CA = '/etc/terrace-test-ca.pem'
CURL = 'curl --cacert ' + CA + ' --silent --max-time 10 '
INPUTS = '/var/lib/terrace-gateway-test'
DOC_INPUTS = '/var/lib/terrace-documenso-inputs'
ESCROW = '/var/lib/rehearsal-escrow'
RECOVERY = '/var/lib/rehearsal-recovery'
ROLLBACK = '/var/lib/rehearsal-rollback'
DEVICE = {name: '/root/' + name + '-functional' for name in ['documenso', 'windmill', 'vaultwarden']}
# Every directory in the off-site scope. The candidate's approved bindings live in the Windmill inputs.
PATHS = [INPUTS, DOC_INPUTS, '/var/lib/terrace-documenso', '/var/lib/terrace-windmill-inputs', '/var/lib/terrace-windmill',
                  '/var/lib/terrace-vaultwarden-inputs', '/var/lib/vaultwarden', '/var/lib/terrace-vaultwarden']
PREPARED = ['terrace-documenso-image', 'terrace-documenso-inputs', 'terrace-documenso-database', 'terrace-windmill-db',
            'terrace-vaultwarden-inputs', 'terrace-vaultwarden-database']
WRITERS = ['postgresql', 'keycloak', 'nginx', 'terrace-documenso', 'terrace-documenso-migrate', 'terrace-documenso-bootstrap',
           'documenso-test-mailpit', 'vaultwarden', 'terrace-vaultwarden-migrate', 'terrace-vaultwarden-bootstrap',
           'terrace-windmill-migrate', 'terrace-windmill-bootstrap', 'podman-terrace-windmill-server', 'podman-terrace-windmill-worker']

generation = 'official'
PLANTED = 'terrace-planted-' + RUN_ID
cutoff = ''  # Set once, when the official writers have stopped.
results: dict[str, Any] = {'schema': 1, 'scope': 'terrace-disposable-synthetic', 'kind': 'nix-migration', 'target': 'external' if OFFSITE else 'guest', 'steps': [], 'checks': {}, 'guests': []}


@contextlib.contextmanager
def step(service, name):
    before = time.monotonic()
    with subtest(service + ': ' + name):
        yield
    results['steps'].append({'service': service, 'name': name, 'seconds': round(time.monotonic() - before, 2)})


def sql(query, database):
    return apps.succeed('runuser -u postgres -- psql -XAtw -v ON_ERROR_STOP=1 -d ' + database + ' -c ' + shlex.quote(query) + ' 2>/dev/null', timeout=30).strip()


def digest(rows, database):
    # One-way, ordered witness. Values never leave PostgreSQL.
    value = sql("SELECT count(*)||':'||coalesce(md5(string_agg(r::text,chr(10) ORDER BY r::text)),'') FROM (" + rows + ') r', database)
    assert re.fullmatch(r'[0-9]+:(?:[0-9a-f]{32})?', value)
    return value


def transfer(source, source_path, target, target_path):
    # Private bytes move through a private host directory, never a command line.
    with tempfile.TemporaryDirectory(prefix='escrow-', dir=source.shared_dir) as private:
        shared = '/tmp/shared/' + Path(private).name + '/value'
        source.succeed('cp -rP --preserve=mode ' + source_path + ' ' + shared)
        target.succeed('cp -rP --preserve=mode ' + shared + ' ' + target_path)


def inactive(units):
    for unit in units:
        values = dict(line.split('=', 1) for line in apps.succeed('systemctl show ' + unit + '.service -p ActiveState,MainPID,ControlPID', timeout=10).splitlines())
        assert values == {'ActiveState': 'inactive', 'MainPID': '0', 'ControlPID': '0'}, unit


def stop(units):
    apps.succeed('systemctl stop ' + ' '.join(unit + '.service' for unit in units), timeout=240)
    inactive(units)


def activate(wanted):
    """Switch the running guest between the official and candidate systems."""
    global generation
    apps.succeed('systemctl stop ' + ' '.join(unit + '.service' for unit in PREPARED), timeout=120)
    base = apps.succeed('readlink -f /run/booted-system').strip()
    system = base + ('/specialisation/nix-candidate' if wanted == 'candidate' else '')
    system = apps.succeed('readlink -f ' + system).strip()
    apps.succeed(system + '/bin/switch-to-configuration test >/var/log/migration-switch.log 2>&1', timeout=180)
    assert apps.succeed('readlink -f /run/current-system').strip() == system
    generation = wanted
    # Activation alone must not start an application.
    inactive([unit for unit in WRITERS if unit != 'postgresql'])


def preload(wanted):
    # The migration unit loads its multi-gigabyte image under a one-CPU limit. Loading it
    # ahead keeps that time out of the outage window.
    apps.succeed('podman load --quiet --input ' + ARTIFACTS[wanted]['windmillArchive'] + ' >/dev/null 2>&1', timeout=900)


def start_identity():
    # Deliberate operator restarts must not consume the production restart guard.
    apps.succeed('systemctl reset-failed keycloak.service 2>/dev/null || true; systemctl start postgresql.target keycloak.service nginx.service', timeout=400)
    apps.wait_until_succeeds(CURL + '--fail https://identity.terrace.invalid/realms/terrace/.well-known/openid-configuration >/dev/null', timeout=120)


def start_documenso():
    apps.succeed('systemctl start terrace-documenso-migrate.service', timeout=300)
    apps.succeed('systemctl start terrace-documenso-bootstrap.service && systemctl start terrace-documenso.service', timeout=360)
    apps.wait_until_succeeds('curl --fail --silent --max-time 5 http://127.0.0.1:13050/api/health | jq -e \'.checks.database.status == "ok"\' >/dev/null', timeout=90)


def start_vaultwarden():
    apps.succeed('systemctl reset-failed vaultwarden.service 2>/dev/null || true; systemctl start terrace-vaultwarden-migrate.service', timeout=300)
    apps.succeed('systemctl start vaultwarden.service && systemctl start terrace-vaultwarden-bootstrap.service', timeout=240)


def start_windmill(migrate=False, approve=False):
    if migrate:
        apps.succeed('systemctl start terrace-windmill-migrate.service', timeout=960)
    if approve:
        # The operator reviews who gets which Keycloak subject, then approves those exact bytes.
        proposal = apps.succeed('terrace-windmill-bindings propose', timeout=30)
        assert '3 new, 0 with a changed subject, 0 removed' in proposal and '@' not in proposal
        apps.succeed('terrace-windmill-bindings approve ' + proposal.split()[-1], timeout=30)
    apps.succeed('systemctl reset-failed podman-terrace-windmill-server.service podman-terrace-windmill-worker.service 2>/dev/null || true; '
                 'systemctl start podman-terrace-windmill-server.service', timeout=960)
    apps.succeed('systemctl start podman-terrace-windmill-worker.service', timeout=960)
    apps.succeed('test -e /run/terrace-windmill-ready')


def quiesce():
    """Stop every writer. PostgreSQL stays up for the logical dumps."""
    stop(['podman-terrace-windmill-worker'])
    stop(['podman-terrace-windmill-server', 'terrace-windmill-bootstrap'])
    stop(['terrace-documenso', 'documenso-test-mailpit', 'vaultwarden'])
    stop(['keycloak', 'nginx'])
    assert apps.succeed('podman ps -q').strip() == ''
    assert sql("SELECT count(*) FROM pg_stat_activity WHERE datname IN ('keycloak','terrace_documenso','terrace_windmill','terrace_vaultwarden')", 'postgres') == '0'


def retained(cutoff):
    """Identity and data that every stage must preserve, in columns both releases share."""
    return {
        'keycloak': {
            'realm': sql("SELECT id FROM realm WHERE name='terrace'", 'keycloak'),
            'people': digest('SELECT id, username, email, enabled FROM user_entity', 'keycloak'),
            'credentials': digest('SELECT id, user_id, secret_data, credential_data FROM credential', 'keycloak'),
        },
        'documenso': {
            'people': digest('SELECT id, email, source, disabled, roles, "twoFactorSecret", "twoFactorBackupCodes" FROM "User"', 'terrace_documenso'),
            'envelopes': digest('SELECT id, status, title, "completedAt" FROM "Envelope"', 'terrace_documenso'),
            'documents': digest('SELECT id, type, data, "initialData" FROM "DocumentData"', 'terrace_documenso'),
            'migrations': digest('SELECT migration_name, checksum FROM _prisma_migrations WHERE finished_at IS NOT NULL', 'terrace_documenso'),
        },
        'windmill': {
            'people': digest('SELECT email, password_hash, login_type, super_admin, disabled, username FROM password', 'terrace_windmill'),
            'members': digest("SELECT email, username, is_admin, operator, disabled FROM usr WHERE workspace_id='terrace'", 'terrace_windmill'),
            'scripts': digest("SELECT path, hash, content, lock, language FROM script WHERE workspace_id='terrace'", 'terrace_windmill'),
            'secrets': digest("SELECT path, value, is_secret FROM variable WHERE workspace_id='terrace'", 'terrace_windmill'),
            'jobs': digest("SELECT id, result FROM v2_job_completed WHERE completed_at <= '" + cutoff + "'", 'terrace_windmill'),
        },
        'vaultwarden': {
            'people': digest('SELECT uuid, email, enabled, akey, private_key, public_key FROM users', 'terrace_vaultwarden'),
            'items': digest('SELECT uuid, user_uuid, name, data FROM ciphers', 'terrace_vaultwarden'),
            'attachments': digest('SELECT id, cipher_uuid, file_name, file_size, akey FROM attachments', 'terrace_vaultwarden'),
            'migrations': digest('SELECT version FROM __diesel_schema_migrations', 'terrace_vaultwarden'),
            'signingKey': apps.succeed('sha256sum /var/lib/vaultwarden/rsa_key.pem').split()[0],
        },
    }


def require_retained(expected):
    actual = retained(cutoff)
    for service, values in expected.items():
        for name, value in values.items():
            assert actual[service][name] == value, 'retained state changed: ' + service + ' ' + name


def activity():
    """Rows that ordinary use adds, to tell pre- and post-migration data apart."""
    return {'documensoAudit': int(sql('SELECT count(*) FROM "UserSecurityAuditLog"', 'terrace_documenso')),
            'windmillJobs': int(sql('SELECT count(*) FROM v2_job_completed', 'terrace_windmill'))}


def browser(service, phase, *flags):
    title = {'documenso': 'Documenso functional browser', 'windmill': 'Windmill functional browser', 'vaultwarden': 'Vaultwarden browser'}[service]
    output = client.succeed(' '.join(['migration-' + service + '-browser', phase, *flags]), timeout=1200).strip()
    assert output == title + ' phase ' + phase + ' passed.'


def running_image(container, image):
    expected = apps.succeed("podman image inspect --format '{{.Id}}' " + image, timeout=20).strip().removeprefix('sha256:')
    actual = apps.succeed("podman inspect --format '{{.Image}}' " + container, timeout=20).strip().removeprefix('sha256:')
    assert re.fullmatch('[0-9a-f]{64}', expected) and actual == expected


def retained_documenso_session():
    # The approved account's first session, created before any migration, still signs it in.
    program = '''
import json, ssl, urllib.request
state = json.load(open("''' + DEVICE['documenso'] + '''/alumni-session.json"))
cookies = [c["name"] + "=" + c["value"] for c in state["cookies"] if c["domain"].lstrip(".") == "documents.terrace.invalid"]
request = urllib.request.Request("https://documents.terrace.invalid/api/auth/session", headers={"Cookie": "; ".join(cookies)})
reply = json.load(urllib.request.urlopen(request, timeout=10, context=ssl.create_default_context(cafile="''' + CA + '''")))
assert reply["user"]["email"] == "local-alumni@terrace.invalid"
'''
    client.succeed('python3 -c ' + shlex.quote(program) + ' >/dev/null 2>&1', timeout=30)


def sign_ins():
    rows = sql("SELECT email||' '||count(*) FROM terrace_audit.windmill_login WHERE outcome='granted' GROUP BY email", 'terrace_windmill')
    return {email: int(count) for email, count in (row.split() for row in rows.splitlines())}


def sign_in_audit():
    return digest('SELECT * FROM terrace_audit.windmill_login', 'terrace_windmill')


def gateway_code_lines():
    """Count gateway log lines with a sign-in code: (real, planted). Never print one."""
    counts = [0, 0]
    for namespace in ['', '--namespace=terrace-apps ']:
        # A failing journalctl fails the check. Only 'no match' from grep may pass.
        output = apps.succeed('set -euo pipefail; umask 077; journalctl -b ' + namespace + '--output=cat --no-pager -u nginx.service >/run/gateway-journal; '
                              '{ grep -E "[?&]code=" /run/gateway-journal || test $? = 1; } >/run/gateway-codes; '
                              '{ grep -vcF ' + PLANTED + ' /run/gateway-codes || test $? = 1; }; { grep -cF ' + PLANTED + ' /run/gateway-codes || test $? = 1; }; '
                              'rm /run/gateway-journal /run/gateway-codes', timeout=30)
        for index, value in enumerate(output.split()):
            counts[index] += int(value)
    return tuple(counts)


def plant_sign_in_code():
    """Make the real gateway log a synthetic code, and require the check to find it."""
    assert gateway_code_lines() == (0, 0)
    # Documenso is still stopped, so nginx logs the refused upstream with request and referrer.
    inactive(['terrace-documenso'])
    url = 'https://windmill.terrace.invalid/user/login_callback/keycloak?code=' + PLANTED
    assert client.succeed(CURL + "-o /dev/null -w '%{http_code}' -e '" + url + "' https://documents.terrace.invalid/planted-control", timeout=15).strip() == '502'
    for _ in range(20):
        real, planted = gateway_code_lines()
        if planted:
            break
        time.sleep(0.5)
    assert (real, planted) == (0, 1), 'the leak check missed a planted sign-in code'


def no_sign_in_codes():
    # A request or referrer with an OAuth code must never reach a log. Counts only.
    real, planted = gateway_code_lines()
    assert real == 0, 'gateway log lines with a sign-in code: ' + str(real)
    # Each guest logged one planted code, so an empty or unreadable journal cannot pass.
    assert planted == 1
    headers = client.succeed(CURL + "-o /dev/null -D - 'https://windmill.terrace.invalid/user/login_callback/keycloak'", timeout=15).lower()
    assert 'referrer-policy: no-referrer' in headers


def verify_artifacts():
    artifacts = ARTIFACTS[generation]
    running_image('terrace-documenso', artifacts['documenso'])
    for mode in ['server', 'worker']:
        running_image('terrace-windmill-' + mode, artifacts['windmill'])
    # Both web vault builds can serve identical bytes, so also check the running process.
    folder = 'WEB_VAULT_FOLDER=' + artifacts['webVault'].removesuffix('/index.html')
    apps.succeed('tr "\\0" "\\n" </proc/$(systemctl show vaultwarden.service -p MainPID --value)/environ | grep -qxF ' + folder, timeout=10)
    expected = apps.succeed('sha256sum ' + artifacts['webVault']).split()[0]
    assert client.succeed('set -o pipefail; ' + CURL + '--fail https://vault.terrace.invalid/ | sha256sum').split()[0] == expected
    marker = apps.succeed('head -n1 /var/lib/terrace-documenso/migrated-image').strip()
    assert (marker == DOCUMENSO_CANDIDATE) == (generation == 'candidate')


def verify_services(label):
    """Fresh individual sign-in and use of the original data for each service."""
    with step('platform', label + ': running artifacts match the ' + generation + ' set and backends stay private'):
        verify_artifacts()
        trust_consistent(client, CA, 'windmill.terrace.invalid:443', NAMES, label)
        for port in [5432, 13050, 18001, 18002, 18222]:
            client.fail('nc -z -w 2 apps ' + str(port), timeout=10)
    with step('documenso', label + ': sign-in, original and signed PDF bytes, signature and encrypted recovery codes'):
        browser('documenso', 'verify', '--signing')
        retained_documenso_session()
    with step('windmill', label + ': sign-in, denied account, original jobs, secret isolation and new worker jobs'):
        if generation == 'candidate':
            before = sign_ins()
            # Approving the first bindings ended the official release's sessions. The one that
            # this sign-in creates must then survive recovery on the replacement host.
            ended = ['--sessions-ended'] if label == 'migrated' else []
            browser('windmill', 'verify', '--roster', '--ce', '--source-keycloak', *ended)
            if ended:
                client.succeed('mv ' + DEVICE['windmill'] + '/alumni-session.json /root/escrow/official-session.json')
            client.succeed('cd ' + DEVICE['windmill'] + ' && rm callback-digests.json && mv source-alumni-session.json alumni-session.json')
            # Every member's sign-in left an audit row that names them.
            assert all(count > before.get(person, 0) for person, count in sign_ins().items()) and len(sign_ins()) == 3
        else:
            # The rollback restored the first official session, which the migration had ended.
            browser('windmill', 'verify', '--roster', '--sessions-ended')
            client.succeed('cd ' + DEVICE['windmill'] + ' && mv source-alumni-session.json alumni-session.json')
    with step('vaultwarden', label + ': sign-in and decryption of original items and attachments'):
        browser('vaultwarden', 'restore')
        assert apps.succeed('python3 /etc/vaultwarden-attachments.py verify', timeout=20).strip() == 'Vaultwarden encrypted attachment inventory verify passed.'
    with step('platform', label + ': no one-time sign-in code in the gateway journal'):
        no_sign_in_codes()


def verify_recovery_access(label):
    with step('platform', label + ': private administrators work without the identity provider'):
        stop(['keycloak'])
        assert apps.succeed('python3 /etc/documenso-recovery.py', timeout=60).strip() == 'Native loopback recovery administrator authenticated without identity.'
        assert apps.succeed('terrace-windmill-inspect', timeout=60).strip() == 'Native Windmill private admin readback passed.'
        assert apps.succeed('terrace-vaultwarden-inspect', timeout=120).strip() == 'Native Vaultwarden private admin readback passed.'
        for request in ['-X POST https://documents.terrace.invalid/api/auth/email-password/authorize', '-X POST https://windmill.terrace.invalid/api/auth/login', 'https://vault.terrace.invalid/admin']:
            assert client.succeed(CURL + "-o /dev/null -w '%{http_code}' " + request, timeout=15).strip() == '403'
        start_identity()


def snapshots():
    listed = json.loads(apps.succeed('terrace-backup restic offsite snapshots --json 2>/dev/null', timeout=60))
    return {item['id']: item for item in listed}


def capture(label, hold=False):
    """One quiescent off-site snapshot. Returns its id and the witness of its content."""
    before = set(snapshots())
    witness = retained(cutoff)
    counts = activity()
    apps.succeed('systemctl start terrace-backup.service', timeout=600)
    [snapshot] = [key for key in snapshots() if key not in before]
    if hold:
        # Retention groups by tags, so this snapshot leaves the ordinary rotation.
        apps.succeed('terrace-backup restic offsite tag --add rollback-hold ' + snapshot + ' >/dev/null 2>&1', timeout=60)
        [snapshot] = [key for key, item in snapshots().items() if 'rollback-hold' in item['tags']]
    apps.succeed('systemctl start terrace-backup-check.service', timeout=600)
    assert retained(cutoff) == witness and activity() == counts
    results['checks'][label + 'Snapshot'] = True
    return snapshot, witness, counts


def restore_snapshot(snapshot, destination):
    apps.succeed('umask 077; terrace-backup-restore --target offsite --snapshot ' + snapshot + ' --dest ' + destination + ' >/var/tmp/migration-restore.log 2>&1', timeout=600)
    apps.succeed("tail -n1 " + destination + "/reconciliation.txt | grep -qx 'RECONCILIATION OK'")


def power_off(machine, role):
    assert machine.process is not None
    pid = machine.process.pid
    start = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()[19]
    machine.execute('systemctl poweroff --no-block', check_return=False, check_output=False, timeout=10)
    machine.wait_for_shutdown(timeout=datetime.timedelta(seconds=90))
    assert machine.process.poll() is not None and not Path(f'/proc/{pid}').exists()
    results['guests'].append({'name': machine.name, 'role': role, 'pid': pid, 'start': start, 'absent': True})


def replace_guest():
    """Destroy the original application guest and its disk, then boot an empty one."""
    power_off(apps, 'original')
    disk = run / 'state' / 'apps.qcow2'
    assert disk.is_file() and not disk.is_symlink()
    disk.unlink()
    retired = apps.state_dir.with_name(apps.state_dir.name + '-original')
    apps.state_dir.rename(retired)
    apps.state_dir.mkdir(mode=0o700)
    apps.start()
    apps.wait_for_unit('multi-user.target')


def guest_target():
    """Authorize a fresh key on the store guest and pin the host key read there."""
    apps.succeed(f"ssh-keygen -q -t ed25519 -N '' -f {ESCROW}/id_ed25519 && chmod 0400 {ESCROW}/id_ed25519")
    public = apps.succeed('cat ' + ESCROW + '/id_ed25519.pub').strip()
    assert re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/=]+ [^\n]*', public)
    store.succeed('install -d -o restic -g users -m 0700 /home/restic/.ssh && echo ' + shlex.quote(public) + ' >/home/restic/.ssh/authorized_keys && chown restic:users /home/restic/.ssh/authorized_keys && chmod 0600 /home/restic/.ssh/authorized_keys')
    # Pin the key read on the target itself, not the one the network offers.
    host_key = ' '.join(store.succeed('cat /etc/ssh/ssh_host_ed25519_key.pub').split()[:2])
    assert re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/=]+', host_key)
    apps.succeed('echo ' + shlex.quote('store ' + host_key) + ' >' + ESCROW + '/known_hosts')
    return 'restic@store'


def external_target():
    """Use a prepared SFTP account. Its private key moves through private files only."""
    with tempfile.TemporaryDirectory(prefix='escrow-', dir=apps.shared_dir) as private:
        shutil.copyfile(run / 'escrow' / 'offsite-identity', Path(private) / 'value')
        apps.succeed('install -m 0400 /tmp/shared/' + Path(private).name + '/value ' + ESCROW + '/id_ed25519')
    name = OFFSITE['host'] if OFFSITE['port'] == 22 else '[' + OFFSITE['host'] + ']:' + str(OFFSITE['port'])
    apps.succeed('echo ' + shlex.quote(name + ' ' + OFFSITE['hostKey']) + ' >' + ESCROW + '/known_hosts')
    return '-p ' + str(OFFSITE['port']) + ' ' + OFFSITE['user'] + '@' + OFFSITE['host']


def private_evidence():
    # Private run directory only. Nothing here is printed.
    destination = run / 'evidence' / 'failure'
    destination.mkdir(mode=0o700)
    for machine, paths in [
        (client, [DEVICE[service] + '/failure*' for service in DEVICE]),
        (apps, ['/var/log/migration-switch.log', '/var/tmp/migration-restore.log', RECOVERY + '/reconciliation.txt', ROLLBACK + '/reconciliation.txt',
                '/var/lib/documenso-test-evidence/app.log', '/run/migration-units.txt', '/run/migration-journal.txt']),
    ]:
        try:
            if machine is apps:
                machine.execute('umask 077; systemctl list-units --failed --plain --no-legend >/run/migration-units.txt; '
                                '{ journalctl -b --no-pager -n 400; journalctl --namespace=terrace-apps -b --no-pager -n 400; } >/run/migration-journal.txt 2>&1', timeout=30)
            with tempfile.TemporaryDirectory(prefix='failure-', dir=machine.shared_dir) as private:
                shared = '/tmp/shared/' + Path(private).name
                machine.execute('for f in ' + ' '.join(paths) + '; do test ! -f "$f" || test "$(stat -c %s "$f")" -gt 4194304 || cp "$f" ' + shared + '/; done; chmod 0600 ' + shared + '/*', timeout=30)
                for artifact in Path(private).iterdir():
                    if artifact.is_file() and not artifact.is_symlink():
                        (destination / (machine.name + '-' + artifact.name)).write_bytes(artifact.read_bytes())
        except Exception:
            print('Private failure evidence from ' + machine.name + ' is incomplete.')
    for artifact in destination.iterdir():
        artifact.chmod(0o600)
    print('Private failure evidence retained; contents suppressed.')


def write_result():
    temporary = run / 'evidence' / 'scenario-result.json.new'
    temporary.write_text(json.dumps(results, indent=2) + '\n')
    temporary.chmod(0o600)
    temporary.rename(temporary.with_suffix(''))


def rehearse():
    global cutoff
    start_all()
    for machine in [apps, store, client]:
        machine.wait_for_unit('multi-user.target')
    store.wait_for_unit('sshd.service')
    client.succeed('install -d -m 0700 /root/escrow /root/.pki/nssdb ' + ' '.join(DEVICE.values()))
    client.succeed('certutil -N -d sql:/root/.pki/nssdb --empty-password && certutil -A -d sql:/root/.pki/nssdb -n TerraceMigrationTest -t C,, -i ' + CA)

    with step('platform', 'official: empty guest, enrollment and explicit first bootstrap'):
        inactive(WRITERS)
        preload('official')
        start_identity()
        apps.succeed('SSL_CERT_FILE=' + CA + ' python3 /etc/gateway-protocol.py seed', timeout=120)
        assert sql("SELECT count(*) FROM user_entity WHERE username='gateway-fixture-bootstrap'", 'keycloak') == '0'
        apps.succeed(f'chmod 0600 {INPUTS}/keycloak.env && truncate -s 0 {INPUTS}/keycloak.env && chmod 0400 {INPUTS}/keycloak.env')
        plant_sign_in_code()
        start_documenso()
        start_windmill(migrate=True)
        start_vaultwarden()
        verify_artifacts()
        for service in DEVICE:
            transfer(apps, INPUTS + '/' + service + '-browser.json', client, DEVICE[service] + '/credentials.json')
        # Master passwords belong to the retained device, never to a server backup.
        apps.succeed('rm ' + INPUTS + '/vaultwarden-browser.json')
    with step('documenso', 'official: sign-in, encrypted account data and a natively signed document'):
        apps.succeed('systemctl start documenso-test-mailpit.service')
        apps.wait_until_succeeds('curl --fail --silent --max-time 2 http://127.0.0.1:8025/api/v1/info >/dev/null', timeout=15)
        transfer(apps, DOC_INPUTS + '/signing.crt', client, DEVICE['documenso'] + '/signing.crt')
        browser('documenso', 'create', '--signing')
        assert apps.succeed('python3 /etc/documenso-signing-proof.py mail', timeout=90).strip() == 'Synthetic signing request captured in the local mail sink.'
        transfer(apps, '/var/lib/terrace-documenso-mail-test/recipient.json', client, DEVICE['documenso'] + '/recipient.json')
        browser('documenso', 'sign')
        assert sql('SELECT count(*) FROM "Envelope" WHERE status=\'COMPLETED\'', 'terrace_documenso') == '1'
    with step('windmill', 'official: sign-in, private secret, script and completed worker jobs'):
        browser('windmill', 'create', '--roster')
    with step('vaultwarden', 'official: sign-in, encrypted items and attachments'):
        browser('vaultwarden', 'create')
        assert apps.succeed('python3 /etc/vaultwarden-attachments.py capture', timeout=20).strip() == 'Vaultwarden encrypted attachment inventory capture passed.'
    with step('platform', 'official: no one-time sign-in code in the gateway journal'):
        no_sign_in_codes()

    with step('platform', 'independent SFTP target, pinned host key and separate escrow'):
        apps.succeed('install -d -m 0700 ' + ESCROW)
        address = external_target() if OFFSITE else guest_target()
        client.succeed('umask 077; head -c 32 /dev/urandom | base64 >/root/escrow/repository-password; chmod 0400 /root/escrow/repository-password')
        transfer(client, '/root/escrow/repository-password', apps, ESCROW + '/repository-password')
        transfer(apps, ESCROW, client, '/root/escrow/apps')
        login = 'ssh -o BatchMode=yes -o UserKnownHostsFile=' + ESCROW + '/known_hosts -i ' + ESCROW + '/id_ed25519 ' + address + ' echo shell-access'
        apps.succeed('terrace-backup init offsite >/dev/null 2>&1')
        # The key has just worked over SFTP, so a silent login is a refused command, not a bad key.
        assert 'shell-access' not in apps.succeed('timeout 15 ' + login + ' </dev/null 2>/dev/null || true')
        if OFFSITE:
            # The unused store guest proves that the snapshots went to the external host.
            store.succeed('test ! -e /home/restic/repository')
        else:
            store.succeed('test -s /home/restic/repository/config && ! jq . /home/restic/repository/config >/dev/null 2>&1')

    with step('windmill', 'migration: candidate image loaded while the official release serves'):
        preload('candidate')
    with step('platform', 'official: quiescent encrypted off-site snapshot held for rollback'):
        quiesce()
        cutoff = sql('SELECT max(completed_at) FROM v2_job_completed', 'terrace_windmill')
        assert re.fullmatch(r'[0-9: .+-]{19,40}', cutoff)
        official_snapshot, official_state, official_counts = capture('official', hold=True)

    with step('platform', 'migration: activate the candidate system with every writer stopped'):
        activate('candidate')
        start_identity()
    with step('documenso', 'migration: official database opened by the Nix-built image'):
        start_documenso()
    with step('windmill', 'migration: official database migrated by the Nix-built image'):
        start_windmill(migrate=True, approve=True)
    with step('vaultwarden', 'migration: official data served by the source-built web vault'):
        start_vaultwarden()
    with step('platform', 'migration: identities and data unchanged before first use'):
        require_retained(official_state)
    verify_services('migrated')
    verify_recovery_access('migrated')

    with step('platform', 'candidate: quiescent encrypted off-site snapshot'):
        quiesce()
        candidate_snapshot, candidate_state, candidate_counts = capture('candidate')
        assert candidate_state == official_state
        audit = sign_in_audit()
        assert all(candidate_counts[key] > official_counts[key] for key in official_counts)
        stop(['postgresql'])

    with step('platform', 'recovery: original guest and disk destroyed, empty replacement booted'):
        replace_guest()
        inactive(WRITERS)
        for wanted in ARTIFACTS:
            preload(wanted)
        activate('candidate')
        for path in [*PATHS, ESCROW]:
            apps.succeed('test ! -e ' + path + ' || { entries="$(ls -A ' + path + ')" && test -z "$entries"; }')
    with step('platform', 'recovery: off-site restore, reconciliation and native database adoption'):
        apps.succeed('test ! -e ' + ESCROW)
        transfer(client, '/root/escrow/apps', apps, ESCROW)
        restore_snapshot(candidate_snapshot, RECOVERY)
        for path in PATHS:
            apps.succeed('mkdir -p ' + path + ' && cp -a ' + RECOVERY + '/files' + path + '/. ' + path + '/ && chown --reference=' + RECOVERY + '/files' + path + ' ' + path + ' && chmod --reference=' + RECOVERY + '/files' + path + ' ' + path)
        directory = apps.succeed('cat /etc/migration-pg-directory').strip()
        assert re.fullmatch('/var/lib/postgresql/[0-9]+', directory)
        apps.succeed('test ! -e ' + directory + ' || { entries="$(ls -A ' + directory + ')" && test -z "$entries"; }')
        apps.succeed(f'install -d -m 0700 -o postgres -g postgres {directory} && cp -a {RECOVERY}/pgdata/. {directory}/ && chown -R postgres:postgres {directory}')
        apps.succeed('systemctl start postgresql.target', timeout=120)
        assert sql('SHOW hba_file', 'postgres').startswith('/nix/store/') and sql('SHOW fsync', 'postgres') == 'on'
        assert sql("SELECT count(*) FROM pg_roles WHERE rolname='terrace-restore'", 'postgres') == '0'
        require_retained(candidate_state)
        assert activity() == candidate_counts and sign_in_audit() == audit
    with step('platform', 'recovery: services start from restored state without a new migration of Windmill'):
        start_identity()
        # The replacement has its own journal, so it needs its own control.
        plant_sign_in_code()
        start_documenso()
        assert '0 new, 0 with a changed subject, 0 removed' in apps.succeed('terrace-windmill-bindings propose', timeout=30)
        start_windmill()
        start_vaultwarden()
        require_retained(candidate_state)
    verify_services('recovered')
    verify_recovery_access('recovered')

    with step('platform', 'rollback: safety snapshot of the candidate state'):
        quiesce()
        _, safety_state, safety_counts = capture('beforeRollback')
        assert safety_state == official_state
    with step('platform', 'rollback: pre-migration snapshot restored from off-site, private inputs unchanged'):
        restore_snapshot(official_snapshot, ROLLBACK)
        for path in [DOC_INPUTS, '/var/lib/terrace-windmill-inputs', '/var/lib/terrace-vaultwarden-inputs', '/var/lib/terrace-vaultwarden']:
            # The binding files are the candidate's only new private inputs. The official release ignores them.
            apps.succeed('diff -r -x subjects.json -x subjects.proposed.json ' + ROLLBACK + '/files' + path + ' ' + path + ' >/dev/null', timeout=30)
    with step('windmill', 'rollback: official database replaces the forward-migrated one and every restored session ends'):
        assert apps.succeed('python3 -B /etc/nix-migration/rollback.py', timeout=240).strip() == 'Windmill off-site rollback passed.'
        assert activity()['windmillJobs'] == official_counts['windmillJobs'] < safety_counts['windmillJobs']
    with step('platform', 'rollback: activate the official system with every writer stopped'):
        activate('official')
        start_identity()
    with step('documenso', 'rollback: official image keeps data written under the candidate'):
        start_documenso()
        assert activity()['documensoAudit'] == safety_counts['documensoAudit'] > official_counts['documensoAudit']
    with step('windmill', 'rollback: official release starts from its original database'):
        start_windmill(migrate=True)
        client.succeed('mv /root/escrow/official-session.json ' + DEVICE['windmill'] + '/alumni-session.json')
    with step('vaultwarden', 'rollback: upstream web vault serves the current data'):
        start_vaultwarden()
        require_retained(official_state)
    verify_services('rolled back')
    verify_recovery_access('rolled back')

    with step('documenso', 'rollback: removed approval ends the retained session and fresh sign-in'):
        stop(['terrace-documenso'])
        apps.succeed(f"cd {DOC_INPUTS} && jq '.approvedUsers |= map(select(.email != \"local-alumni@terrace.invalid\"))' secrets.json 2>/dev/null >next.json && chmod 0400 next.json && mv next.json secrets.json && systemctl restart terrace-documenso-inputs.service", timeout=120)
        apps.succeed('systemctl start terrace-documenso-bootstrap.service && systemctl start terrace-documenso.service', timeout=300)
        browser('documenso', 'disabled')
    with step('windmill', 'rollback: removed approval ends the retained session and fresh sign-in'):
        apps.succeed("cd /var/lib/terrace-windmill-inputs && jq '.approvedUsers |= map(select(.email != \"local-alumni@terrace.invalid\"))' bootstrap.json 2>/dev/null >next.json && chmod 0400 next.json && mv next.json bootstrap.json && systemctl start terrace-windmill-bootstrap.service", timeout=150)
        browser('windmill', 'disabled')

    with step('platform', 'rolled back: backups resume and the held snapshot survives retention'):
        quiesce()
        capture('rolledBack')
        # An unheld older snapshot is gone, so the hold is what kept this one.
        assert official_snapshot in snapshots() and candidate_snapshot not in snapshots()
        stop(['postgresql'])
    with step('platform', 'every guest stopped'):
        for machine, role in [(apps, 'replacement'), (store, 'offsite'), (client, 'device')]:
            power_off(machine, role)
    results['checks']['allGuestsStopped'] = True


try:
    rehearse()
except BaseException:
    results['failed'] = True
    write_result()
    private_evidence()
    raise
write_result()
print('Nix migration rehearsal passed ' + str(len(results['steps'])) + ' steps: official data migrated, recovered off-site on an empty guest and rolled back.')
