"""Repository initialization and role config binding tests with synthetic runner."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
import rehearsal_lease_driver as driver
import time
import unittest
from types import SimpleNamespace

import rehearsal_pair_repository as repository
import rehearsal_production_pair as pair


class ChildResult:
    code = 0
    reason = None
    gone = True

    def __init__(self, output=b""): self.output = output


class FakeRunner:
    def __init__(self): self.configs = {"app": b"app encrypted restic config", "relay": b"relay encrypted restic config"}; self.ids = {}; self.calls=[]
    def run(self, argv, timeout, *, label, cwd, env, grace, interrupted):
        self.calls.append((list(argv),dict(env),timeout,grace))
        if interrupted(): return SimpleNamespace(code=1, reason="interrupted", gone=True, output=b"")
        if argv[0].endswith("sftp"):
            batch = Path(argv[argv.index("-b") + 1]).read_text()
            role = "app" if "repository/app" in batch else "relay"
            if batch.startswith("@cd /repository/"):
                assert batch.endswith("\n@ls -1a\n")
                return ChildResult(b".\n..\n")
            dest = Path(batch.split()[-1]); dest.write_bytes(self.configs[role]); dest.chmod(0o600)
            return ChildResult()
        uri = argv[argv.index("--repo") + 1]
        role = "app" if "/repository/app" in uri else "relay"
        if argv[-1] == "init": self.ids.setdefault(role, [])
        if argv[-2:] == ["snapshots", "--json"]:
            return ChildResult(json.dumps([{"id": sid} for sid in self.ids.get(role, [])]).encode())
        return ChildResult()


class StorageCall:
    def __init__(self, run, pair_run, directory):
        self.plan = SimpleNamespace(run=run, pair_run=pair_run, expires_at=int(time.time())+1000)
        self.directory=directory; self.step="initialize-storage"; self.timeout_seconds=100
        self.deadline=time.monotonic()+100; self.monotonic=time.monotonic; self.interrupted=lambda:False
    def run_child(self, runner, argv, *, env, grace):
        result=runner.run(argv, self.deadline-self.monotonic(), label=self.step,
                          cwd=self.directory, env=env, grace=grace, interrupted=self.interrupted)
        if result.reason=="interrupted": raise InterruptedError
        pair.require(result.code==0 and result.gone and result.reason is None, "test child failed")
        return result.output


class PairCall(pair.Call):
    def run_child(self, runner, argv, *, env, grace):
        result=runner.run(argv, self.deadline-self.monotonic(), label=self.step,
                          cwd=self.directory, env=env, grace=grace, interrupted=self.interrupted)
        if result.reason=="interrupted": raise InterruptedError
        pair.require(result.code==0 and result.gone and result.reason is None, "test child failed")
        return result.output


class RepositoryTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir="/tmp"); self.root=Path(self.temp.name).resolve(); self.root.chmod(0o700)
        self.host="192.0.2.30"; self.run="a"*32; self.pairrun="b"*32
        self.endpoint_dir=self.root/self.run; self.endpoint_dir.mkdir(mode=0o700)
        self.pin=self.endpoint_dir/"known_hosts"; self.pin.write_text(self.host+" ssh-ed25519 AAAATEST\n"); self.pin.chmod(0o600)
        self.admin=self.endpoint_dir/"admin"; self.admin.write_text("synthetic key"); self.admin.chmod(0o600)
        self.endpoint=SimpleNamespace(run=self.run,host=self.host,expires_at=int(time.time())+900,
                                      known_hosts=self.pin,admin_identity=self.admin)
        self.credentials=[]
        for role in repository.ROLES:
            ident=self.endpoint_dir/(role+"-identity"); ident.write_text(f"-----BEGIN OPENSSH PRIVATE KEY-----\n{role}\n"); ident.chmod(0o600)
            pw=self.endpoint_dir/(role+"-password"); pw.write_text(f"synthetic-{role}-password"); pw.chmod(0o600)
            kh=self.endpoint_dir/(role+"-known_hosts"); kh.write_bytes(self.pin.read_bytes()); kh.chmod(0o600)
            self.credentials.append(repository.RoleCredential(role, f"tr-{role}-w-{self.run[:8]}",
                self.run, self.host, ident, pw, kh, f"repository/{role}"))
        self.runner=FakeRunner()
        self.adapter=repository.PairRepository(self.endpoint, self.credentials, self.runner, Path("/nix/bin/restic"))

    def tearDown(self): self.temp.cleanup()

    def test_restic_json_uses_only_stdout_and_still_requires_success(self):
        program = self.root / "restic"
        adapter = repository.PairRepository(self.endpoint, self.credentials, driver.Runner(), program)
        call = pair.Call(SimpleNamespace(run=self.run, pair_run=self.pairrun), self.endpoint_dir,
                         "initialize-storage", 20, lambda: False, time.monotonic() + 20, time.monotonic)
        for code in (0, 1):
            program.write_text(f"#!{sys.executable}\nimport sys\nprint('diagnostic', file=sys.stderr)\n"
                               f"print('[]')\nsys.exit({code})\n")
            program.chmod(0o700)
            if code:
                with self.assertRaises(pair.Refused):
                    adapter._restic(call, self.credentials[0], ["snapshots", "--json"])
            else:
                self.assertEqual(adapter._restic(call, self.credentials[0], ["snapshots", "--json"]), b"[]\n")

    def test_init_empty_role_repos_and_bind_configs_to_snapshot(self):
        pairdir=self.root/self.pairrun; pairdir.mkdir(mode=0o700)
        init=StorageCall(self.run,self.pairrun,self.endpoint_dir)
        configs=self.adapter.initialize(init)
        self.assertEqual(set(configs),set(repository.ROLES))
        self.assertEqual(configs["app"],hashlib.sha256(self.runner.configs["app"]).hexdigest())
        init_argv=next(argv for argv,_,_,_ in self.runner.calls if argv[-1]=="init")
        self.assertTrue(any(arg.startswith("sftp.args=") and "StrictHostKeyChecking=yes" in arg
                            and "UserKnownHostsFile=" in arg for arg in init_argv))
        self.assertNotIn("synthetic-app-password", " ".join(init_argv))
        plan=pair.Plan(self.pairrun,"a"*64,"b"*64,"c"*64,"d"*64,"1"*64,"2"*64,"3"*64,int(time.time())+800)
        check=PairCall(plan,pairdir,"preflight",100,lambda:False,time.monotonic()+100,time.monotonic)
        self.assertEqual(self.adapter.verify_configs(check),configs)
        sid="f"*64; self.runner.ids["app"]=[sid]
        backup=PairCall(plan,pairdir,"backup-app",100,lambda:False,time.monotonic()+100,time.monotonic)
        host=pair.Host("original","app",1,2)
        self.assertEqual(self.adapter.repository_config(backup,host,sid),configs["app"])

    def test_nonempty_repo_fails_before_init_and_rerun_fails_closed(self):
        def populated(argv,timeout,*,label,cwd,env,grace,interrupted):
            if argv[0].endswith("sftp"): return ChildResult(b"config\n")
            return ChildResult()
        self.runner.run=populated
        call=StorageCall(self.run,self.pairrun,self.endpoint_dir)
        with self.assertRaises(pair.Refused): self.adapter.initialize(call)
        self.assertFalse((self.endpoint_dir/repository.RECEIPT).exists())

    def test_repository_initialization_reads_actual_sftp_batch_output(self):
        executable = shutil.which("sftp")
        if executable is None:
            self.skipTest("requires local OpenSSH sftp")
        sftp = Path(executable).resolve()
        candidates = (sftp.parents[1] / "libexec/sftp-server", Path("/usr/lib/openssh/sftp-server"),
                      Path("/usr/libexec/sftp-server"))
        server = next((path for path in candidates if path.is_file()), None)
        if server is None:
            self.skipTest("requires local OpenSSH sftp-server")

        original_run = self.runner.run
        for role in repository.ROLES:
            (self.root / role).mkdir()

        def native_listing(argv, timeout, **options):
            if argv[0].endswith("sftp"):
                path = Path(argv[argv.index("-b") + 1])
                contents = path.read_text()
                if contents.startswith("@cd /repository/"):
                    role = contents.splitlines()[0].rsplit("/", 1)[1]
                    path.write_text(contents.replace(f"/repository/{role}", str(self.root / role)))
                    result = subprocess.run([str(sftp), "-q", "-D", str(server), "-b", str(path)],
                                            capture_output=True, timeout=5, check=True)
                    return ChildResult(result.stdout)
            return original_run(argv, timeout, **options)

        self.runner.run = native_listing
        result = self.adapter.initialize(StorageCall(self.run, self.pairrun, self.endpoint_dir))
        self.assertEqual(set(result), set(repository.ROLES))

    def test_distinct_role_identities_and_pin_are_required(self):
        duplicate=list(self.credentials); duplicate[1]=repository.RoleCredential("relay",duplicate[1].username,
            self.run,self.host,duplicate[0].identity,duplicate[1].password_file,duplicate[1].known_hosts,"repository/relay")
        with self.assertRaises(pair.Refused): repository.PairRepository(self.endpoint,duplicate,self.runner,Path("/nix/bin/restic"))


if __name__=="__main__": unittest.main()
