# Isolated VMs exercise the production app witness, backup, readback and replacement restore.
{
  pkgs,
  release,
  contract,
  sopsModule,
}: let
  lib = pkgs.lib;
  clean = import ../clean-source.nix;
  names = ["web.terrace.invalid" "cms.terrace.invalid" "identity.terrace.invalid"];
  storageUser = "tr-app-w-aaaa2222";
  fixture = "/run/terrace-pair-app-fixture";
  evidence = "/run/terrace-pair-app-backup-proof";
  repository = "${fixture}/jail/repository/app";
  primaryPort = 22433;
  replacementRepositoryPort = 22434;
  # Disposable trust anchors for this VM only. Guest service secrets are generated at runtime.
  keys =
    pkgs.runCommand "terrace-pair-app-test-keys" {
      nativeBuildInputs = [pkgs.age pkgs.openssh pkgs.openssl];
    } ''
      umask 077
      mkdir "$out"
      ssh-keygen -q -t ed25519 -N "" -f "$TMPDIR/operator"
      cp "$TMPDIR/operator.pub" "$out/operator.pub"
      ssh-keygen -q -t ed25519 -N "" -f "$out/repository-host"
      age-keygen -pq=false -o "$out/escrow.age" 2>/dev/null
      age-keygen -y "$out/escrow.age" >"$out/escrow.pub"
      openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -sha256 -addext "basicConstraints=critical,CA:TRUE,pathlen:0" -addext "keyUsage=critical,keyCertSign,cRLSign" -subj /CN=TerracePairAppFixture -keyout "$out/ca-key.pem" -out "$out/ca.pem" 2>/dev/null
    '';
  publicKey = name: lib.removeSuffix "\n" (builtins.readFile "${keys}/${name}.pub");
  escrowRecipient = lib.removeSuffix "\n" (builtins.readFile "${keys}/escrow.pub");
  ca = "${keys}/ca.pem";
  extension = pkgs.writeText "terrace-pair-app-test-leaf.ext" ''
    basicConstraints=critical,CA:FALSE
    keyUsage=critical,digitalSignature,keyEncipherment
    extendedKeyUsage=serverAuth
    subjectAltName=${lib.concatMapStringsSep "," (name: "DNS:${name}") names}
  '';
  repositorySshd = port:
    pkgs.writeText "terrace-pair-app-test-repository-sshd" ''
      Port ${toString port}
      ListenAddress 127.0.0.1
      HostKey ${fixture}/repository-host
      PidFile ${fixture}/repository-sshd.pid
      AllowUsers ${storageUser}
      AuthenticationMethods publickey
      PasswordAuthentication no
      KbdInteractiveAuthentication no
      PubkeyAuthentication yes
      PermitRootLogin no
      DisableForwarding yes
      PermitTTY no
      UsePAM yes
      AuthorizedKeysFile ${fixture}/authorized_keys
      ForceCommand internal-sftp -d /
      ChrootDirectory ${fixture}/jail
      Subsystem sftp internal-sftp
    '';
  native =
    pkgs.runCommand "terrace-pair-app-test-native-commands" {
      nativeBuildInputs = [pkgs.python3];
    } ''
      mkdir "$out"
      PYTHONPATH=${clean ../../infra/cloud}:${clean ../../infra/nixos} python3 -B - "$out" <<'PY'
      import json
      from pathlib import Path
      import shlex
      import sys

      from rehearsal_pair_app_probe import FIXTURE_ROLES, MEDIA
      from rehearsal_pair_forward import VERIFY_LISTENER
      from rehearsal_pair_hold import READ_HOLD, units_for
      from rehearsal_pair_hosts import (
          ACTIVE_HOLDS, BACKUP_PRIMARY, FILE_ROOTS, INSTALLED, LIST_SNAPSHOTS, MIGRATE,
          NEW, PG, QUIESCE, READ_ESCROW_DIGEST, READ_MANIFEST, REQUIRED_FILES, SWEEP_MARKER, UNADOPTED, VERIFY_IDENTITY,
      )
      from rehearsal_pair_hosts_secrets import APP_USERS_STDIN

      out = Path(sys.argv[1])
      units = units_for("app")
      before_backup = [unit for unit in units if unit not in PG]
      prefix = INSTALLED

      def read_hold(units):
          return prefix + 'set -- "$expected_boot" "$expected_system" "$role" ' + shlex.join(units) + "\n" + READ_HOLD

      def quiesce(units):
          return prefix + "set -- " + shlex.join(units) + "\n" + QUIESCE

      scripts = {
          "unadopted": prefix + UNADOPTED,
          "new": prefix + VERIFY_LISTENER + NEW,
          "migrate": prefix + MIGRATE,
          "active-holds": prefix + "set -- " + shlex.quote(SWEEP_MARKER) + "\n" + ACTIVE_HOLDS,
          "read-hold": read_hold(units),
          "read-hold-before-backup": read_hold(before_backup),
          "stop-timers": quiesce([unit for unit in before_backup if unit.endswith(".timer")]),
          "stop-services": quiesce([unit for unit in before_backup if not unit.endswith(".timer")]),
          "stop-postgresql": quiesce(PG),
          "verify-identity": prefix + VERIFY_IDENTITY,
          "list-snapshots": prefix + VERIFY_LISTENER + LIST_SNAPSHOTS,
          "backup-primary": prefix + VERIFY_LISTENER + BACKUP_PRIMARY,
          "read-manifest": prefix + READ_MANIFEST,
          "read-escrow-digest": prefix + READ_ESCROW_DIGEST,
          "capture-policy.json": json.dumps({
              "required": REQUIRED_FILES["app"],
              "roots": FILE_ROOTS["app"],
              "media": "/var/lib/terrace-cms-media/" + MEDIA,
          }),
          "users-stdin.py": APP_USERS_STDIN,
          "users-roles.json": json.dumps(FIXTURE_ROLES),
      }
      for name, body in scripts.items():
          (out / name).write_text(body)
      PY
      cp ${../../infra/cloud/rehearsal_pair_reader.py} "$out/rehearsal_pair_reader.py"
      cp ${../../infra/cloud/rehearsal_lease.py} "$out/rehearsal_lease.py"
    '';
  verifyCapture = pkgs.writeText "terrace-pair-app-backup-readback.py" ''
    import os
    from pathlib import Path
    import re
    import shutil
    import stat
    import sys
    import tempfile

    sys.path.insert(0, "${native}")
    from rehearsal_lease import parse_json, read_private, write_private
    from rehearsal_pair_reader import MAX_EXPECTED, readback

    snapshot, config, media_digest = sys.argv[1:]
    workspace = Path("${evidence}")
    escrow = read_private(workspace / "escrow-digest", 65)
    assert re.fullmatch(rb"[0-9a-f]{64}\n", escrow)
    files = parse_json(read_private(workspace / "source-files.json", MAX_EXPECTED))
    policy = parse_json(Path("${native}/capture-policy.json").read_bytes())
    assert type(files) is dict and set(policy["required"]).issubset(files)
    assert all(path.startswith(tuple(policy["roots"])) for path in files)
    assert files[policy["media"]] == media_digest

    def copy_private(source, destination):
        info = Path(source).lstat()
        assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        shutil.copyfile(source, destination)
        Path(destination).chmod(0o600)

    # The copy models the reader's independent encrypted export from the VM's storage jail.
    with tempfile.TemporaryDirectory(prefix="reader-", dir=workspace) as directory:
        stage = Path(directory)
        exported = stage / "repository"
        shutil.copytree("${repository}", exported, symlinks=True, copy_function=copy_private)
        for root, _, _ in os.walk(exported, followlinks=False):
            Path(root).chmod(0o700)
        password = stage / "password"
        guest_password = Path("/run/secrets/backup/primary/repository-password").resolve(strict=True)
        info = guest_password.lstat()
        assert info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o400 and info.st_size == 64
        copy_private(guest_password, password)
        expected = {"schema": 1, "host": "app", "tag": "terrace", "snapshotId": snapshot,
                    "configSha256": config, "escrowSha256": escrow.decode("ascii").rstrip("\n"), "files": files}
        result = readback(exported, password, expected, stage / "restored", timeout=105)
        assert result["status"] == "verified" and result["snapshotId"] == snapshot and result["files"] == len(files)
    write_private(workspace / "snapshot.json", expected)
    print("Pair app snapshot and source manifest verified.")
  '';
  probe = ../../infra/cloud/rehearsal_pair_app_probe.py;
  setup = pkgs.writeShellScript "terrace-pair-app-test-setup" ''
    set -euo pipefail
    umask 077
    work=$(mktemp -d /dev/shm/terrace-pair-app.XXXXXX)
    trap 'rm -rf -- "$work"' EXIT
    export TERRACE_SECRETS_STORE="$work/store" SOPS_AGE_KEY_FILE="$work/escrow.age"
    export TERRACE_SECRETS_SCRATCH="$work" TERRACE_ESCROW_RECIPIENT=${escrowRecipient}
    install -m 0600 ${keys}/escrow.age "$SOPS_AGE_KEY_FILE"
    install -d -m 0700 "$TERRACE_SECRETS_STORE"
    install -m 0644 ${keys}/escrow.pub "$TERRACE_SECRETS_STORE/escrow.recipient"
    terrace-secrets host create app --role app --stage "$work/stage"
    terrace-secrets generate app
    openssl req -new -newkey rsa:2048 -nodes -subj /CN=web.terrace.invalid \
      -keyout "$work/leaf-key.pem" -out "$work/leaf.req"
    openssl x509 -req -in "$work/leaf.req" -CA ${ca} -CAkey ${keys}/ca-key.pem \
      -set_serial "0x$(openssl rand -hex 8)" -days 30 -sha256 -extfile ${extension} -out "$work/leaf.pem"
    terrace-secrets set app tls/key <"$work/leaf-key.pem"
    terrace-secrets set app tls/certificate <"$work/leaf.pem"
    python3 -I -B ${native}/users-stdin.py "$(cat ${native}/users-roles.json)" \
      "$(command -v terrace-secrets)" set app rehearsal/users-json --rehearsal
    terrace-secrets check app --rehearsal

    install -d -m 0755 ${fixture} ${fixture}/jail ${fixture}/jail/repository
    install -d -m 0700 -o ${storageUser} -g users ${repository}
    install -m 0600 ${keys}/repository-host ${fixture}/repository-host
    terrace-secrets public app backup/primary/sftp-key >${fixture}/authorized_keys
    chmod 0644 ${fixture}/authorized_keys

    install -m 0600 "$work/stage/ssh_host_ed25519_key" /etc/ssh/ssh_host_ed25519_key
    install -m 0644 "$work/stage/ssh_host_ed25519_key.pub" /etc/ssh/ssh_host_ed25519_key.pub
    systemctl restart sshd.service
    terrace-secrets install <"$TERRACE_SECRETS_STORE/hosts/app/secrets.sops.json"
    terrace-secrets host unstage app --stage "$work/stage"
    start_deadline=$((SECONDS + 15))
    systemctl start pair-app-probe-repository.service
    until ss -H -ltn 'sport = :${toString primaryPort}' | grep -q '127.0.0.1:'; do
      (( SECONDS < start_deadline ))
      sleep 0.2
    done
    terrace-backup init primary
  '';
  exportReplacement = pkgs.writeShellScript "terrace-pair-app-export-replacement" ''
    set -euo pipefail
    umask 077
    export SOPS_AGE_KEY_FILE
    work=$(mktemp -d /dev/shm/terrace-pair-rekey.XXXXXX)
    trap 'rm -rf -- "$work"' EXIT
    SOPS_AGE_KEY_FILE="$work/escrow.age"
    install -m 0600 ${keys}/escrow.age "$SOPS_AGE_KEY_FILE"
    exchange=$1
    original_key=$(cut -d ' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)
    replacement_key=$(cut -d ' ' -f1,2 "$exchange/host.pub")
    test "$original_key" != "$replacement_key"
    recipient=$(${pkgs.ssh-to-age}/bin/ssh-to-age <"$exchange/host.pub")
    ${pkgs.sops}/bin/sops decrypt --input-type json --output-type json /var/lib/terrace-secrets/secrets.sops.json |
      ${pkgs.sops}/bin/sops encrypt --age "$recipient,${escrowRecipient}" --input-type json --output-type json \
        --filename-override secrets.sops.json >"$exchange/replacement.sops.json"
    cp ${fixture}/authorized_keys "$exchange/authorized_keys"
    cp ${evidence}/snapshot.json ${evidence}/seed.json "$exchange/"
    systemctl stop pair-app-probe-repository.service
    tar -C ${repository} -cf "$exchange/repository.tar" .
  '';
  importReplacement = pkgs.writeShellScript "terrace-pair-app-import-replacement" ''
    set -euo pipefail
    umask 077
    exchange=$1
    cmp -s /etc/ssh/ssh_host_ed25519_key.pub "$exchange/host.pub"
    install -d -m 0755 ${fixture} ${fixture}/jail ${fixture}/jail/repository
    install -d -m 0700 -o ${storageUser} -g users ${repository}
    install -m 0600 ${keys}/repository-host ${fixture}/repository-host
    install -m 0644 "$exchange/authorized_keys" ${fixture}/authorized_keys
    tar --extract --file "$exchange/repository.tar" --directory ${repository} --no-same-owner
    chown -R ${storageUser}:users ${repository}
    install -d -m 0700 ${evidence}
    install -m 0600 "$exchange/replacement.sops.json" "$exchange/snapshot.json" "$exchange/seed.json" ${evidence}/
    systemctl start pair-app-probe-repository.service
    start_deadline=$((SECONDS + 15))
    until ss -H -ltn 'sport = :${toString replacementRepositoryPort}' | grep -q '127.0.0.1:'; do
      (( SECONDS < start_deadline ))
      sleep 0.2
    done
  '';
  appNode = port: {...}: {
    imports = [sopsModule ./app.nix];
    networking.hostName = "app";
    virtualisation = {
      vlans = [];
      memorySize = 9216;
      cores = 2;
      diskSize = 4096;
    };
    terrace.production = {
      instance = "rehearsal";
      memoryMiB = 9216;
      inherit escrowRecipient;
      operatorKeys = [(publicKey "operator")];
      tls.trustAnchorFile = ca;
      app = {
        webHostname = "web.terrace.invalid";
        cmsHostname = "cms.terrace.invalid";
        identityHostname = "identity.terrace.invalid";
        identityContract = contract;
        releaseMigrations = release.migrations;
        backup.primary = {
          repository = "sftp:${storageUser}@127.0.0.1:repository/app";
          port = primaryPort;
          knownHosts = "[127.0.0.1]:${toString primaryPort} ${publicKey "repository-host"}";
        };
      };
    };
    terrace.website = {
      webPackage = release.web;
      cmsPackage = release.cms;
      inherit (release) revision;
    };
    environment.etc."terrace/pair-app-ca.pem".source = ca;
    documentation.doc.enable = false;
    environment.systemPackages = [pkgs.iproute2 pkgs.openssh pkgs.openssl pkgs.python3 pkgs.restic];
    services.openssh = lib.mkIf (port == replacementRepositoryPort) {
      authorizedKeysFiles = lib.mkAfter ["${fixture}/operator.pub"];
      settings = {
        AllowTcpForwarding = "remote";
        GatewayPorts = "no";
        PermitListen = "127.0.0.1:${toString primaryPort}";
      };
    };
    sops.secrets."rehearsal/users-json".mode = "0400";
    users.users.${storageUser} = {
      isNormalUser = true;
      home = "/";
      createHome = false;
    };
    systemd.services =
      lib.genAttrs ["terrace-cms" "terrace-cms-migrate" "terrace-cms-sweep" "terrace-web"] (_: {
        environment.NODE_EXTRA_CA_CERTS = ca;
      })
      // {
        pair-app-probe-repository.serviceConfig = {
          Type = "exec";
          ExecStart = "${pkgs.openssh}/bin/sshd -D -e -f ${repositorySshd port}";
          StandardOutput = "null";
          StandardError = "null";
          LimitCORE = 0;
        };
      };
  };
in {
  name = "terrace-production-pair-app-backup";
  nodes.app = appNode primaryPort;
  nodes.replacement = appNode replacementRepositoryPort;
  testScript = ''
    from datetime import datetime
    import json
    from pathlib import Path
    import re
    import shlex
    import tempfile

    def boot_app(machine):
        machine.start()
        machine.wait_for_unit("multi-user.target")
        # Populate only absent install links for the directly booted test closure.
        machine.succeed("""
          set -eu
          running=$(readlink -e /run/current-system)
          if ! test -e /run/booted-system && ! test -L /run/booted-system; then
            ln -s "$running" /run/booted-system
          fi
          profile=/nix/var/nix/profiles/system
          if ! test -e "$profile" && ! test -L "$profile"; then
            nix-env -p "$profile" --set "$running"
          fi
          test "$(readlink -e /run/booted-system)" = "$running"
          test "$(readlink -e "$profile")" = "$running"
        """)

    boot_app(app)
    boot = app.succeed("cat /proc/sys/kernel/random/boot_id").strip()
    system = app.succeed("readlink -e /run/current-system").strip()

    def guard(name, timeout=30):
        return app.succeed(shlex.join(["bash", "${native}/" + name, boot, system, "app"]), timeout=timeout)

    def backup_command(name, seconds, output=None):
        argv = ["timeout", "--kill-after=5", str(seconds), "bash", "${native}/" + name, boot, system, "app"]
        command = shlex.join(argv)
        if output:
            command = "umask 077; " + command + " >" + shlex.quote(output)
        return app.succeed(command, timeout=seconds + 16)

    def observe(mode, seconds, output=None):
        command = "timeout --kill-after=5 " + str(seconds) + ' python3 -I -B -c "$(cat ${probe})" ' + mode
        if output:
            command = "umask 077; " + command + " >" + shlex.quote(output) + " && cat " + shlex.quote(output)
        data = json.loads(app.succeed(command, timeout=seconds + 15))
        assert set(data) == {"cmsEdit", "media", "oidcSigningIdentity", "memberIdentity"}
        assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in data.values())
        return data

    with subtest("blank profile reports inactive writers with native status metadata"):
        status = app.succeed("terrace-production status").splitlines()
        assert status[:2] == ["not adopted: no writer starts at boot", "inactive"]
        assert any(line.startswith("running system: ") for line in status[2:])
        guard("unadopted")
        assert guard("read-hold").startswith("terrace-held-v1 " + boot + "\n")

    with subtest("real SOPS install, loopback Restic repository and native adoption"):
        app.succeed("${setup} >/dev/null 2>&1", timeout=120)
        guard("new", timeout=200)
        guard("migrate", timeout=140)
        assert guard("active-holds").strip() == "terrace-active-holds-v1"

    with subtest("real app probe seeds and rereads the pinned CMS and Keycloak"):
        app.succeed("install -d -m 0700 ${evidence}")
        seeded = observe("seed", 190, "${evidence}/seed.json")
        covered = int(app.succeed("date +%s").strip())
        assert guard("active-holds").strip() == "terrace-active-holds-v1"
        assert observe("observe", 90) == seeded
        assert guard("active-holds").strip() == "terrace-active-holds-v1"

    with subtest("native app backup runs with PostgreSQL as the last service online"):
        config = app.succeed("sha256sum ${repository}/config | cut -d ' ' -f 1").strip()
        assert re.fullmatch(r"[0-9a-f]{64}", config)
        backup_command("stop-timers", 20)
        backup_command("verify-identity", 15)
        backup_command("stop-services", 35)
        assert backup_command("read-hold-before-backup", 15).startswith("terrace-held-v1 " + boot + "\n")
        quiesced = int(app.succeed("date +%s").strip())
        try:
            assert json.loads(backup_command("list-snapshots", 25)) == []
            print("initial backup parent mode", app.succeed("stat -c %a /var/lib/terrace-backup").strip())
            backup_command("backup-primary", 290)
            assert app.succeed("stat -c %u:%g:%a /var/lib/terrace-backup").strip() == "0:0:711"
            snapshots = json.loads(backup_command("list-snapshots", 25))
        finally:
            backup_command("stop-postgresql", 25)
        assert len(snapshots) == 1
        snapshot, = snapshots
        identifier = snapshot["id"]
        assert re.fullmatch(r"[0-9a-f]{64}", identifier)
        assert snapshot["hostname"] == "app" and snapshot["tags"] == ["terrace"]
        stamp = datetime.fromisoformat(snapshot["time"])
        assert stamp.utcoffset() is not None
        taken = int(stamp.timestamp())
        assert covered <= quiesced <= taken <= int(app.succeed("date +%s").strip())

    with subtest("actual source manifest matches every restored file from the encrypted backup"):
        held = backup_command("read-hold", 15)
        assert held.startswith("terrace-held-v1 " + boot + "\n")
        backup_command("read-manifest", 25, "${evidence}/source-files.json")
        backup_command("read-escrow-digest", 15, "${evidence}/escrow-digest")
        verify = ["python3", "-I", "-B", "${verifyCapture}", identifier, config, seeded["media"]]
        assert app.succeed(shlex.join(verify), timeout=120).strip() == "Pair app snapshot and source manifest verified."
        assert backup_command("read-hold", 15) == held

    with subtest("blank replacement runs the bounded app restore adapter and real app witness"):
        with tempfile.TemporaryDirectory(prefix="pair-app-replacement-", dir=app.shared_dir) as private:
            exchange = "/tmp/shared/" + Path(private).name
            boot_app(replacement)
            replacement.wait_for_unit("sshd.service")
            assert replacement.succeed("cat /proc/sys/kernel/random/boot_id").strip() != boot
            replacement.succeed(shlex.join(["install", "-m", "0600", "/etc/ssh/ssh_host_ed25519_key.pub",
                                             exchange + "/host.pub"]))
            app.succeed(shlex.join(["${exportReplacement}", exchange]) + " >/dev/null 2>&1", timeout=120)
            assert backup_command("read-hold", 15) == held
            app.shutdown()
            replacement.succeed(shlex.join(["${importReplacement}", exchange]) + " >/dev/null 2>&1", timeout=120)
        command = ["python3", "-I", "-B", "${./pair-app-probe-restore.py}",
                   "${clean ../../infra/cloud}", "${clean ../../infra/nixos}", "${evidence}", "${fixture}",
                   "${toString primaryPort}", "${toString replacementRepositoryPort}", str(covered), str(taken)]
        result = replacement.succeed(shlex.join(command), timeout=1070).strip()
        assert re.fullmatch(r"Pair app restored and verified in [0-9]+\.[0-9]s\.", result)
        print(result)
        replacement.shutdown()
  '';
}
