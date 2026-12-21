"""Bounded private-fixture/receipt checks; real SSO/jobs belong to the VM check."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import ast
import textwrap
import unittest
from unittest.mock import Mock
import contextlib
import io
import re

SPEC = importlib.util.spec_from_file_location('windmill_functional', Path(__file__).parents[2] / 'platform/windmill-functional/functional-browser.py')
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def test_script(source):
    # Render only the known standalone Nix inserts for the default (no upgrade) driver.
    script = source.split('testScript =',1)[1].split("''",1)[1].rsplit("'';",1)[0]
    inserts = {
        '${pkgs.lib.optionalString nativeUpgrade (builtins.readFile ./windmill-functional/ce-driver.py)}',
        '${pkgs.lib.optionalString nativeUpgrade "run_ce()"}',
        '${import ./test-trust.nix {inherit pkgs;}}',
        '${pkgs.lib.optionalString (upgradeImage != null) upgrade.driver}',
        '${pkgs.lib.optionalString (upgradeImage != null) "prepare_upgrade()"}',
        '${pkgs.lib.optionalString (upgradeImage != null) "run_upgrade()"}',
        '${pkgs.lib.optionalString (upgradeImage != null) upgrade.failureCleanup}',
    }
    return textwrap.dedent('\n'.join(line for line in script.splitlines() if line.strip() not in inserts))

class FunctionalReceipt(unittest.TestCase):
    def test_old_layout_observations_accept_numeric_facts_without_denial_assumptions(self):
        source=(Path(__file__).parents[2]/'platform/windmill-test.nix').read_text()
        tree=ast.parse(test_script(source))
        loops=[node for node in ast.walk(tree) if isinstance(node,ast.For) and ast.unparse(node.target)=='(label, row)']
        lengths=[node for node in ast.walk(tree) if isinstance(node,ast.Assert) and ast.unparse(node.test)=='len(old_parents) == 2']
        self.assertEqual(len(loops),1);self.assertEqual(len(lengths),1)
        code=compile(ast.Module(body=lengths+loops,type_ignores=[]),'<reviewed-old-layout-gate>','exec')
        for values,accepted in [(['0 755 0','44123 700 1'],True),(['0 777 1','0 777 1'],True),
                                (['0 0 0','999999 70 1'],True),(['4294967296 755 0','0 755 0'],False),(['0 888 0','0 755 0'],False),
                                (['0 755 2','0 755 0'],False),(['PRIVATE_MARKER','0 755 0'],False),(['0 755 0'],False)]:
            output=io.StringIO()
            with contextlib.redirect_stdout(output):
                if accepted:exec(code,{'re':re,'old_parents':values})
                else:
                    with self.assertRaises(AssertionError):exec(code,{'re':re,'old_parents':values})
            self.assertNotIn('PRIVATE_MARKER',output.getvalue())

    def receipt(self):
        return {'workspace':'terrace','script':'f/sso-rehearsal/proof','privateVariable':'u/operator/sso-private',
                'privateDigest':'a'*64,'job':'11111111-1111-1111-1111-111111111111','resultDigest':'b'*64,
                'operator':{'username':'operator','email':'local-member@terrace.invalid'},
                'administrator':{'username':'administrator','email':'local-editorial-admin@terrace.invalid'}}

    def test_ce_requires_a_digest_match_and_denies_both_operators(self):
        receipt = {'privateDigest': module.digest('synthetic')}
        def check(owner=403, other=401, admin=200, value='synthetic', ce=True):
            roles = {'admin': admin, 'owner': owner, 'other': other}
            def read(role):
                response = Mock(status=roles[role])
                response.json.return_value = value
                return response
            module.verify_secret_reads(read, 'admin', 'owner', 'other', receipt, ce)

        check()
        check(owner=200, ce=False)
        for change in [{'owner': 200}, {'owner': 500}, {'other': 200}, {'other': 403},
                       {'admin': 403}, {'value': 'changed'}, {'ce': False}]:
            with self.subTest(change=change), self.assertRaises(AssertionError):
                check(**change)

    def test_receipt_contains_stable_data_without_session_credentials(self):
        value=self.receipt()
        self.assertEqual(module.validated_receipt(value),value)
        for change in [{'token':'PRIVATE'},{'script':'https://outside.invalid/'},{'privateVariable':'../outside'},
                       {'job':'invalid'},{'resultDigest':'not-a-digest'}]:
            with self.assertRaises((AssertionError,ValueError)):
                module.validated_receipt({**value,**change})

    def test_private_receipts_are_exclusive_and_owner_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'receipt.json'
            module.private_write(path,self.receipt())
            self.assertEqual(path.stat().st_mode&0o777,0o600)
            self.assertEqual(module.private_read(path),self.receipt())
            with self.assertRaises(FileExistsError):module.private_write(path,{})
            path.chmod(0o644)
            with self.assertRaises(AssertionError):module.private_read(path)

    def test_symlink_fifo_and_growth_bound_reject_without_blocking(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); path=root/'file';module.private_write(path,{})
            link=root/'link';link.symlink_to(path)
            with self.assertRaises(OSError):module.private_read(link)
            import os
            fifo=root/'fifo';os.mkfifo(fifo,0o600)
            with self.assertRaises(AssertionError):module.private_read(fifo)
            path.write_bytes(b' '*131073)
            with self.assertRaises(AssertionError):module.private_read(path)

    def test_corrupt_fixture_error_does_not_expose_private_excerpt(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'credentials.json';path.write_text('{"PRIVATE_MARKER":broken');path.chmod(0o600)
            code="import importlib.util,sys;from pathlib import Path;s=importlib.util.spec_from_file_location('x',sys.argv[1]);m=importlib.util.module_from_spec(s);s.loader.exec_module(m);m.ROOT=Path(sys.argv[2]);sys.argv=['x','create'];m.entrypoint()"
            result=subprocess.run([sys.executable,'-c',code,str(SPEC.origin),directory],capture_output=True,text=True,timeout=5)
            self.assertEqual(result.returncode,1)
            self.assertEqual(result.stdout,'')
            self.assertEqual(result.stderr,'Windmill functional check failed at private fixture validation; private diagnostics suppressed.\n')
            self.assertNotIn('PRIVATE_MARKER',result.stderr)

    def test_digest_transfer_stays_private_and_alive_until_checked(self):
        import shlex
        source = (Path(__file__).parents[2] / 'platform/windmill-functional-test.nix').read_text()
        script = test_script(source)
        body = script[script.index('def browser('):script.index('def stopped(')]
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            def client_run(command, timeout):
                if 'functional-browser.py' in command:
                    return 'Windmill functional browser phase verify passed.'
                [where] = directory.iterdir()
                module.private_write(where / 'callback-digests.json', ['a' * 64])
                return ''
            def host_run(command, timeout):
                [where] = directory.iterdir()
                path = where / 'callback-digests.json'
                self.assertTrue(path.is_file())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                if 'source_callback_logs.py' in command:
                    return 'Windmill callback journal check passed.'
                return ''
            host = Mock(shared_dir=root, succeed=Mock(side_effect=host_run))
            client = Mock(shared_dir=root, succeed=Mock(side_effect=client_run))
            scope = dict(host=host, client=client, CA='fixture', roster_enabled=True,
                         Path=Path, shlex=shlex, tempfile=tempfile, print=Mock())
            exec(body, scope)
            scope['browser']('verify', ce=True, source=True)
            self.assertEqual(host.succeed.call_count, 3)
            self.assertIn('rm -f /run/windmill-callback-digests.json', host.succeed.call_args.args[0])
            self.assertEqual(list(directory.iterdir()), [])

    def test_final_listener_gate_rejects_inspection_errors(self):
        source=(Path(__file__).parents[2]/'platform/windmill-functional-test.nix').read_text()
        tree=ast.parse(test_script(source))
        commands=[node.args[0].value for node in ast.walk(tree) if isinstance(node,ast.Call)
                  and isinstance(node.func,ast.Attribute) and node.func.attr=='succeed' and node.args
                  and isinstance(node.args[0],ast.Constant) and isinstance(node.args[0].value,str)
                  and node.args[0].value.startswith('listeners=') and ':18001' in node.args[0].value]
        self.assertEqual(len(commands),1)
        for body,success in [('return 7',False),("printf 'LISTENER\\n'",False),('return 0',True)]:
            result=subprocess.run(['/bin/bash','-c','ss() { '+body+'; }; '+commands[0]],capture_output=True,text=True,timeout=3)
            self.assertEqual(result.returncode==0,success)

    def test_frontend_paths_drop_queries_fragments_private_ids_and_other_origins(self):
        self.assertEqual(module.frontend_route('https://windmill.terrace.invalid/api/oauth/list_logins?PRIVATE#PRIVATE'),'/api/oauth/list_logins')
        self.assertEqual(module.frontend_route('https://windmill.terrace.invalid/_app/immutable/entry/start.Abc_123.js?PRIVATE'),'/_app/immutable/entry/start.Abc_123.js')
        for value in ['https://PRIVATE@windmill.terrace.invalid/api/version','https://outside.invalid/PRIVATE',
                      'https://windmill.terrace.invalid:PRIVATE/api/version','https://[PRIVATE']:
            self.assertEqual(module.frontend_route(value),'other-origin')
        self.assertEqual(module.frontend_route('https://windmill.terrace.invalid/api/w/PRIVATE/variables/get_value/PRIVATE'),'other-api')
        self.assertEqual(module.frontend_route('https://windmill.terrace.invalid/_app/PRIVATE'),'other-static-asset')

    def test_frontend_positive_and_failure_metadata_stay_bounded_and_suppress_values(self):
        facts={}
        self.assertTrue(module.frontend_response(facts,'https://windmill.terrace.invalid/_app/immutable/chunks/app.ABC.js?PRIVATE',200,'script','application/javascript'))
        self.assertEqual(facts['/_app/immutable/chunks/app.ABC.js'],{'status':200,'kind':'script','mime':'application/javascript'})
        module.frontend_response(facts,'https://windmill.terrace.invalid/api/version?PRIVATE',503,'PRIVATE','PRIVATE')
        self.assertEqual(facts['/api/version'],{'status':503,'kind':'other','mime':'other'})
        retained=[module.frontend_response(facts,f'https://windmill.terrace.invalid/_app/immutable/chunks/test{index}.js',404,'script','text/html') for index in range(100)]
        self.assertEqual(len(facts),64)
        self.assertIn(False,retained)
        self.assertIn('/_app/immutable/chunks/test99.js',facts)
        self.assertEqual(module.network_error_kind('net::ERR_CONNECTION_REFUSED'),'net::ERR_CONNECTION_REFUSED')
        self.assertEqual(module.network_error_kind('PRIVATE'),'other-network-error')
        self.assertEqual(module.page_error_kind('Failed to fetch dynamically imported module: PRIVATE'),'dynamic-import')
        self.assertEqual(module.page_error_kind('PRIVATE'),'other-page-error')
        self.assertEqual(module.page_error_class('SyntaxError'),'SyntaxError')
        self.assertEqual(module.page_error_class('PRIVATE'),'other-error-class')
        self.assertNotIn('PRIVATE',str(facts))

    def test_each_login_begins_with_unobserved_auth_and_independent_frontend_facts(self):
        prior=module.auth_facts();prior.update(providerRequestObserved=True,callbackStatus=400,pkceS256=True,challengePresent=True)
        self.assertEqual(module.auth_facts(),{'providerRequestObserved':False,'callbackStatus':None,'pkceS256':None,'challengePresent':None})
        old=module.frontend_facts();old['responses']['/api/version']={'status':503}
        self.assertEqual(module.frontend_facts()['responses'],{})

    def test_completed_job_diagnostics_retain_only_booleans_not_private_payloads(self):
        owner={'email':'operator@terrace.invalid','username':'operator'}
        self.assertEqual(module.completion_facts({'success':True,'result':{'status':'synthetic-per-user-job-ok'},
            'email':owner['email'],'created_by':owner['username'],'logs':'PRIVATE'},owner),
            {'success':True,'resultMatches':True,'ownerMatches':True})
        observed=module.completion_facts({'success':'PRIVATE','result':{'error':'PRIVATE'},
            'email':'PRIVATE','created_by':'PRIVATE','token':'PRIVATE'},owner)
        self.assertEqual(observed,{'success':None,'resultMatches':False,'ownerMatches':False})
        self.assertNotIn('PRIVATE',str(observed))

    def test_native_cached_session_converges_within_bound_without_accepting_errors_or_late_denial(self):
        now=[0.0]
        def clock():return now[0]
        def pause(seconds):now[0]+=seconds
        self.assertEqual(module.wait_for_session_denial(lambda:200 if now[0]<120 else 401,clock,pause),120000)
        now[0]=0
        with self.assertRaises(AssertionError):module.wait_for_session_denial(lambda:200,clock,pause)
        self.assertEqual(now[0],130)
        with self.assertRaises(AssertionError):module.wait_for_session_denial(lambda:500,clock,pause)
        now[0]=0
        def late():now[0]=131;return 401
        with self.assertRaises(AssertionError):module.wait_for_session_denial(late,clock,pause)


    def test_roster_receipt_has_only_stable_job_and_source_identities(self):
        value={'workspace':'terrace','script':'f/sso-rehearsal/roster-proof','scriptDigest':'a'*64,
               'sourceDigest':'b'*64,'contractDigest':'c'*64,'lockDigest':'d'*64,
               'job':'00000000-0000-0000-0000-000000000001','resultDigest':'e'*64,
               'operator':{'username':'member','email':'member@terrace.invalid'}}
        self.assertEqual(module.validated_roster_receipt(value),value)
        for change in [{'token':'PRIVATE'},{'script':'../PRIVATE'},{'lockDigest':'PRIVATE'},{'job':'PRIVATE'},
                       {'operator':{'username':'member','email':'PRIVATE'}}]:
            with self.assertRaises((AssertionError,ValueError)):
                module.validated_roster_receipt({**value,**change})

    def test_roster_bundle_rejects_changed_code_lock_schema_or_unsafe_file(self):
        import hashlib,json,os
        original=module.ROSTER_BUNDLE
        try:
            with tempfile.TemporaryDirectory() as directory:
                root=Path(directory);module.ROSTER_BUNDLE=root
                content='def main():return {}';lock='# py: 3.12\n'
                manifest={'schema':1,'scriptDigest':hashlib.sha256(content.encode()).hexdigest(),
                          'result':{'status':'synthetic-roster-contract-ok','tests':11,'sourceDigest':'a'*64,
                                    'contractDigest':'b'*64,'lockDigest':hashlib.sha256(lock.encode()).hexdigest()}}
                (root/'roster-job.py').write_text(content);(root/'lock.txt').write_text(lock)
                (root/'manifest.json').write_text(json.dumps(manifest))
                self.assertEqual(module.roster_bundle(),(content,lock,manifest))
                (root/'lock.txt').write_text(lock+'PRIVATE')
                with self.assertRaises(AssertionError):module.roster_bundle()
                (root/'lock.txt').write_text(lock);(root/'roster-job.py').write_text(content+'#PRIVATE')
                with self.assertRaises(AssertionError):module.roster_bundle()
                (root/'roster-job.py').unlink();os.mkfifo(root/'roster-job.py')
                with self.assertRaises(AssertionError):module.roster_bundle()
        finally:module.ROSTER_BUNDLE=original


if __name__=='__main__':unittest.main()
