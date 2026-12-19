# Evaluation only; the certificate and key-shaped strings are public stand-ins.
let
  platform = builtins.getFlake "path:${toString ../../platform}";
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  lib = pkgs.lib;
  publicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEoUtCnNlZBsJyHCk+HjpH1L4sIv9N4G3mFVL/+UuUYQ";
  deployKey = name: character: name + ":" + lib.concatStrings (lib.replicate 43 character) + "=";
  inputs = {
    disk = "/dev/sda";
    operatorKeys = ["${publicKey} eval-only"];
    escrowRecipient = "age1" + lib.concatStrings (lib.replicate 58 "q");
    deployKeys = [(deployKey "terrace-eval-deploy-1" "A") (deployKey "terrace-eval-spare-1" "B")];
    runCa = pkgs.writeText "relay-lease-eval-ca" "eval only";
    backupRepository = "sftp:terrace@backup.terrace.invalid:run-fixture/relay";
    backupPort = 23;
    backupHostKey = publicKey;
    wombRevision = lib.concatStrings (lib.replicate 40 "a");
  };
  build = changes: import ./lease-relay-host.nix (inputs // changes);
  relay = build {};
  cfg = relay.evaluated.config;
  prod = cfg.terrace.production;
  target = cfg.terrace.backup.targets.primary;
  headscale = cfg.services.headscale;
  manifest = builtins.fromJSON cfg.environment.etc."terrace/system.json".text;
  knownHosts = config: config.environment.etc."terrace/backup/primary-known-hosts".text;
  rejected = changes: !(builtins.tryEval (build changes).install.drvPath).success;
  invalid = [
    {backupRepository = "local:/var/relay";}
    {backupRepository = "sftp:backup.terrace.invalid:relay";}
    {backupRepository = "sftp:terrace:password@backup.terrace.invalid:relay";}
    {backupRepository = "sftp:terrace@backup.terrace.invalid:/relay";}
    {backupRepository = "sftp:terrace@backup.terrace.invalid:../relay";}
    {backupRepository = "sftp:terrace@backup.terrace.invalid:run-fixture/app";}
    {backupRepository = "sftp:terrace@-backup.terrace.invalid:relay";}
    {backupHostKey = "${publicKey}\nsecond-host ${publicKey}";}
    {backupHostKey = "ssh-rsa AAAA";}
    {backupPort = 0;}
    {backupPort = 80;}
    {backupPort = 65536;}
    {backupPort = "23";}
    {deployKeys = [(builtins.head inputs.deployKeys) (builtins.head inputs.deployKeys)];}
    {disk = "/dev/sda1";}
    {runCa = "/nix/store/string-is-not-a-certificate-path";}
  ];
in
  assert lib.assertMsg (relay.install.drvPath
    != ""
    && builtins.attrNames relay.installOutputs == ["device" "disko" "installer" "role" "schema" "system"]
    && relay.installOutputs.schema == 1
    && relay.installOutputs.role == "relay"
    && relay.installOutputs.device == "/dev/sda"
    && relay.installOutputs.system.drvPath == cfg.system.build.toplevel.drvPath
    && relay.installOutputs.disko.drvPath == cfg.system.build.diskoScript.drvPath
    && relay.installOutputs.installer.drvPath == cfg.system.build.nixos-install.drvPath
    && lib.hasInfix "-nixos-system-relay-" (toString relay.installOutputs.system)
    && lib.hasSuffix "-disko" (toString relay.installOutputs.disko)
    && lib.hasSuffix "-nixos-install" (toString relay.installOutputs.installer)) "Relay install manifest differs from the rescue planner contract.";
  assert lib.assertMsg (cfg.networking.hostName == "relay" && cfg.networking.useDHCP && cfg.networking.interfaces == {} && cfg.boot.loader.systemd-boot.enable && !cfg.boot.loader.efi.canTouchEfiVariables && cfg.disko.devices.disk.system.device == inputs.disk) "Relay Hetzner hardware differs.";
  assert lib.assertMsg (prod.role == "relay" && prod.instance == "rehearsal" && !prod.rehearsalHarness && manifest.website == null && manifest.wombRevision == inputs.wombRevision && !cfg.services.k3s.enable && !cfg.services.postgresql.enable) "Relay unexpectedly depends on the app or VM harness.";
  assert lib.assertMsg (prod.publicHostnames == ["relay.terrace.invalid"] && headscale.settings.server_url == "https://relay.terrace.invalid" && headscale.settings.dns.base_domain == "nodes.terrace.invalid" && headscale.settings.derp.server.ipv4 == "192.0.2.10" && headscale.address == "127.0.0.1") "Relay synthetic names or listeners differ.";
  assert lib.assertMsg (prod.tls.mode == "manual" && prod.tls.trustAnchorFile == "${inputs.runCa}" && lib.hasPrefix "/run/secrets/" prod.tls.keyFile && !cfg.services.nginx.virtualHosts."relay.terrace.invalid".enableACME) "Relay manual TLS settings differ.";
  assert lib.assertMsg (lib.sort lib.lessThan (lib.unique cfg.networking.firewall.allowedTCPPorts) == [22 80 443] && cfg.networking.firewall.allowedUDPPorts == [3478] && cfg.services.openssh.settings.PermitRootLogin == "no") "Relay firewall or SSH differs.";
  assert lib.assertMsg (target.enable && target.repository == inputs.backupRepository && target.sftp.port == 23 && cfg.terrace.backup.headscale.enable && knownHosts cfg == "[backup.terrace.invalid]:23 ${publicKey}\n" && knownHosts (build {backupPort = 22;}).evaluated.config == "backup.terrace.invalid ${publicKey}\n") "Relay backup repository or SFTP pin differs.";
  assert lib.assertMsg (prod.restoreHeldTimers == ["terrace-backup" "terrace-backup-check" "terrace-backup-freshness"] && cfg.systemd.services.headscale.wantedBy == ["terrace-production.target"] && cfg.systemd.services.nginx.wantedBy == ["terrace-production.target"] && cfg.systemd.services.terrace-production-boot.unitConfig.ConditionPathExists == "/var/lib/terrace-production/adopted" && lib.all (name: cfg.systemd.timers.${name}.unitConfig.ConditionPathExists == "!/var/lib/terrace-production/timers-held") prod.restoreHeldTimers) "Relay adoption and restored timer holds differ.";
  assert lib.all (changes: lib.assertMsg (rejected changes) "Relay lease accepted invalid fields: ${toString (builtins.attrNames changes)}") invalid; "PASS: production relay lease install outputs and invariants; ${toString (builtins.length invalid)} rejected inputs"
