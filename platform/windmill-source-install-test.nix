# First install of the source-built Windmill, then recovery on a blank host.
# The official image never runs here. See docs/windmill-host.md.
{
  pkgs,
  contract,
}: let
  directory = "/var/lib/terrace-gateway-test";
  inputs = "/var/lib/terrace-windmill-inputs";
  escrow = "/var/lib/windmill-test-escrow";
  serviceAddress = "192.168.1.100";
  hostnames = ["windmill.terrace.invalid" "identity.terrace.invalid"];
  ownershipTag = "name=opt/terrace-windmill-source-install,string=${builtins.hashFile "sha256" ./windmill-functional/install-driver.py}";
  certificate = import ./windmill-functional/certificate.nix {inherit pkgs;};
  fixture = import ./windmill-functional/functional-fixture-package.nix {inherit pkgs contract;};
  rosterBundle = import ./windmill-functional/roster-package.nix {inherit pkgs;};
  base = import ./windmill-test.nix {
    inherit pkgs contract;
    fixtureProgram = "${fixture}/functional-fixture.ts";
    tlsFixture = certificate;
  };
  # Throwaway key for the synthetic backup store. Never used outside these guests.
  sshKey = pkgs.runCommand "windmill-install-test-ssh-key" {nativeBuildInputs = [pkgs.openssh];} ''
    mkdir $out
    ssh-keygen -q -t ed25519 -N "" -C synthetic -f $out/id
  '';
  application = {lib, ...}: {
    imports = [base.nodes.host];
    virtualisation.diskSize = lib.mkForce 20480;
    virtualisation.qemu.options = ["-fw_cfg" ownershipTag];
    terrace.windmill = {
      membershipRuntime = true;
      sourceBuild.enable = true;
    };
    terrace.backup = {
      enable = true;
      postgresql.databases = ["keycloak"];
      targets.primary = {
        enable = true;
        repository = "sftp:restic@vault:repository";
        passwordFile = "${escrow}/repository-password";
        sftp = {
          identityFile = "${escrow}/id_ed25519";
          knownHostsFile = "${escrow}/known_hosts";
        };
      };
    };
    systemd.timers = lib.genAttrs ["terrace-backup" "terrace-backup-check" "terrace-backup-freshness"] (_: {wantedBy = lib.mkForce [];});
  };
in {
  name = "terrace-windmill-source-install";
  nodes = {
    host = {...}: {
      imports = [application];
      systemd.services.keycloak.serviceConfig.EnvironmentFile = "${directory}/keycloak.env";
      environment.etc."gateway-protocol.py".source = ./website-gateway/protocol.py;
    };
    # Same configuration on an empty disk. Nothing starts before the restore,
    # and no fixture program can create inputs here.
    replacement = {lib, ...}: {
      imports = [application];
      systemd.services =
        lib.genAttrs ["keycloak" "nginx" "postgresql"] (_: {wantedBy = lib.mkForce [];})
        // {
          windmill-test-inputs = {
            requiredBy = lib.mkForce [];
            script = lib.mkForce "exit 1";
          };
        };
      systemd.targets.postgresql.wantedBy = lib.mkForce [];
      systemd.timers.terrace-identity-health.wantedBy = lib.mkForce [];
    };
    vault = {...}: {
      services.openssh = {
        enable = true;
        extraConfig = ''
          Match User restic
            ForceCommand internal-sftp
            AllowTcpForwarding no
            PermitTTY no
        '';
      };
      users.users.restic = {
        isNormalUser = true;
        openssh.authorizedKeys.keyFiles = ["${sshKey}/id.pub"];
      };
    };
    client = {
      lib,
      nodes,
      ...
    }: {
      imports = [base.nodes.client];
      networking.hosts = lib.mkForce {
        "127.0.0.1" = ["localhost"];
        ${serviceAddress} = hostnames;
        ${nodes.host.networking.primaryIPAddress} = ["host"];
      };
      virtualisation = {
        memorySize = 2048;
        cores = 2;
        qemu.options = ["-fw_cfg" ownershipTag];
      };
      documentation.doc.enable = false;
      environment.systemPackages = [pkgs.nssTools (pkgs.python3.withPackages (ps: [ps.playwright]))];
      environment.variables.TERRACE_BROWSER_BINARY = "${pkgs.chromium}/bin/chromium";
      environment.etc."windmill-functional-browser.py".source = ./windmill-functional/functional-browser.py;
      environment.etc."windmill-roster".source = rosterBundle;
    };
  };
  testScript = {nodes, ...}: ''
    CA = "${certificate}/ca.pem"
    DIRECTORY = "${directory}"
    INPUTS = "${inputs}"
    ESCROW = "${escrow}"
    SSH_KEY = "${sshKey}/id"
    ADDRESS = "${serviceAddress}"
    PG_DATA = "${nodes.replacement.services.postgresql.dataDir}"
    ${builtins.readFile ./windmill-functional/install-driver.py}
  '';
}
