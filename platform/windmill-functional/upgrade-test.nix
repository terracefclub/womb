{
  pkgs,
  image,
}: let
  current = builtins.fromJSON (builtins.readFile ../windmill/release.json);
  version = "1.917.0";
  latestMigration = 20261216223540;
  programs = pkgs.runCommand "terrace-windmill-upgrade-programs" {} ''
    mkdir -p "$out"
    cp ${./tls_matrix.py} "$out/tls_matrix.py"
    cp ${./upgrade.py} "$out/upgrade.py"
    cp ${../windmill/recovery.py} "$out/recovery.py"
  '';
  runner = "${pkgs.python3}/bin/python /etc/windmill-upgrade/upgrade.py";
  command =
    runner
    + " "
    + pkgs.lib.escapeShellArgs ([
        (toString image)
        "terrace/windmill:${version}"
        (toString current.latestMigration)
        (toString latestMigration)
      ]
      ++ current.backgroundMigrations);
in {
  hostModule = {config, ...}: {
    # Hold the original OCI image, candidate image and both logical dumps.
    virtualisation.diskSize = pkgs.lib.mkForce 24576;
    virtualisation.qemu.options = ["-fw_cfg" "name=opt/terrace-windmill-upgrade,string=synthetic-windmill-upgrade-v1"];
    boot.kernelModules = ["qemu_fw_cfg"];
    system.extraDependencies = [image];
    environment.systemPackages = [config.services.postgresql.package pkgs.openssl];
    environment.etc."windmill-upgrade".source = programs;
  };
  failureCleanup = "remove_upgrade_receipt_after_failure()";
  driver = ''
    def prepare_upgrade():
        with subtest("Windmill gateway verified TLS 1.3 key exchange"):
            result = host.succeed("${pkgs.python3}/bin/python -B /etc/windmill-upgrade/tls_matrix.py", timeout=50)
            print("Windmill TLS groups " + result.strip())
        receipt = "/run/terrace-windmill-upgrade-receipt.json"
        host.succeed("test ! -e " + receipt)
        assert not str(host.shared_dir).startswith("/nix/store/")
        with tempfile.TemporaryDirectory(prefix="windmill-upgrade-receipt-", dir=host.shared_dir) as private:
            shared_receipt = "/tmp/shared/" + Path(private).name + "/receipt.json"
            client.succeed("cp --preserve=mode /root/windmill-functional/receipt.json " + shared_receipt, timeout=10)
            host.succeed("install -m 0600 " + shared_receipt + " " + receipt, timeout=10)
        assert host.succeed(${builtins.toJSON (runner + " --preflight")}, timeout=45).strip() == "Original Windmill script, private variable and job readback passed."

    def remove_upgrade_receipt():
        host.succeed("rm -f /run/terrace-windmill-upgrade-receipt.json", timeout=10)

    def remove_upgrade_receipt_after_failure():
        try:
            remove_upgrade_receipt()
        except Exception:
            print("Synthetic Windmill upgrade receipt cleanup failed; original failure retained.")

    def run_upgrade():
        with subtest("candidate migration, isolated worker, fresh restore and database rollback"):
            client.fail("nc -z -w 2 host 18004", timeout=5)
            assert host.succeed(${builtins.toJSON command}, timeout=900).strip() == "Windmill candidate migration, worker, restart, fresh restore and database rollback passed."
            client.fail("nc -z -w 2 host 18004", timeout=5)
        remove_upgrade_receipt()
  '';
}
