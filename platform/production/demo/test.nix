# The demonstration of the full production profile on two disposable virtual machines (docs/production-demo.md): the
# production app role with every application at `instance = "rehearsal"`, and the operator's machine, which is also the
# people's device and the off-site backup store. scenario.py is the run. Synthetic `.invalid` names; every key is made
# for this run and never committed.
{
  pkgs,
  release,
  contract,
  sopsModule,
  runId,
}: let
  lib = pkgs.lib;
  memoryMiB = 18432;
  names = {
    web = "web.terrace.invalid";
    cms = "cms.terrace.invalid";
    identity = "identity.terrace.invalid";
    documents = "documents.terrace.invalid";
    automation = "windmill.terrace.invalid";
    vault = "vault.terrace.invalid";
  };
  trust = "/etc/terrace-rehearsal-ca.pem";
  ca = pkgs.runCommand "terrace-demo-ca-${runId}" {nativeBuildInputs = [pkgs.openssl];} ''
    mkdir $out
    openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days 365 \
      -keyout $out/ca-key.pem -out $out/ca.pem -subj /CN=TerraceDemonstrationCA \
      -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1
  '';
  # Made at build time so that their public halves can be pinned in the host, as an owner's are.
  keys = pkgs.runCommand "terrace-demo-keys-${runId}" {nativeBuildInputs = [pkgs.openssh pkgs.age pkgs.nix];} ''
    mkdir $out
    ssh-keygen -q -t ed25519 -N "" -C demo-operator -f $out/operator
    ssh-keygen -q -t ed25519 -N "" -C demo-repository -f $out/repository-host
    age-keygen -pq=false -o $out/escrow.age 2>/dev/null
    age-keygen -y $out/escrow.age >$out/escrow.pub
    export HOME=$TMPDIR NIX_STATE_DIR=$TMPDIR/state NIX_CONF_DIR=$TMPDIR/conf
    nix --extra-experimental-features nix-command key generate-secret --key-name terrace-demo-deploy-1 >$out/deploy.sec
    nix --extra-experimental-features nix-command key convert-secret-to-public <$out/deploy.sec >$out/deploy.pub
  '';
  public = file: lib.removeSuffix "\n" (builtins.readFile "${keys}/${file}");
  python = pkgs.python3.withPackages (ps: [ps.playwright]);
  browser = name: program:
    pkgs.writeShellScriptBin "demo-${name}-browser" ''
      export SSL_CERT_FILE=${trust} NODE_EXTRA_CA_CERTS=${trust} TERRACE_BROWSER_BINARY=${pkgs.chromium}/bin/chromium
      exec ${python}/bin/python3 ${program} "$@"
    '';
  users = pkgs.runCommand "terrace-demo-users" {} ''
    mkdir $out
    cp -r ${contract}/. $out/
    cp ${../rehearsal-users.ts} $out/rehearsal-users.ts
  '';
  extension = pkgs.writeText "terrace-demo-leaf.ext" ''
    basicConstraints=critical,CA:FALSE
    keyUsage=critical,digitalSignature,keyEncipherment
    extendedKeyUsage=serverAuth
    subjectAltName=${lib.concatMapStringsSep "," (name: "DNS:${name}") (lib.attrValues names)}
  '';
  secrets = pkgs.writeShellApplication {
    name = "demo-secrets";
    runtimeInputs = [tool pkgs.openssl pkgs.bun pkgs.jq pkgs.python3 pkgs.coreutils];
    text = "ca=${ca} extension=${extension} users=${users}\n" + builtins.readFile ./secrets.sh;
  };
  tool = pkgs.callPackage ../package.nix {};
  deploy = pkgs.writeShellApplication {
    name = "terrace-deploy";
    runtimeInputs = [pkgs.nix pkgs.openssh pkgs.coreutils pkgs.gnugrep];
    text = builtins.readFile ../terrace-deploy.sh;
  };
  # The next release of each application: the same program as another build, so the profile treats it as an update.
  # Changes between real versions are proven elsewhere (docs/production-demo.md, "What it does not show").
  rebuilt = let
    another = image: pkgs.runCommand "terrace-demo-next-${image.name}" {} "cp ${image} $out";
    vaultwarden = import ../../vaultwarden/release.nix {inherit pkgs;};
    server =
      pkgs.runCommand "terrace-demo-next-${vaultwarden.server.name}" {
        passthru = {
          inherit (vaultwarden.server) src webvault;
          # NixOS's module asks for its PostgreSQL build, which this already is.
          override = _: server;
        };
        meta.mainProgram = "vaultwarden";
      }
      "cp -r ${vaultwarden.server} $out";
  in {
    terrace = {
      documenso.sourceImage = another (import ../../documenso/source).image;
      windmill.sourceBuild.image = another (import ../../windmill/source).image;
      vaultwarden.release =
        vaultwarden
        // {
          migrations = 48;
          inherit server;
        };
    };
  };
in {
  name = "terrace-production-demo-${runId}";
  globalTimeout = 12600;
  # The machines hand memory they no longer use back to the builder. Otherwise their file caches grow to their full
  # size, and a builder that limits what all builds may use together (falcon: 23 GiB) slows them to a standstill.
  defaults.virtualisation.qemu.options = ["-device virtio-balloon-pci,free-page-reporting=on"];
  nodes = {
    operator = {nodes, ...}: {
      virtualisation = {
        memorySize = 6144;
        cores = 4;
        diskSize = 12288;
        # Registered in this guest's store, so that it signs and copies them like a build machine.
        additionalPaths = [nodes.app.system.build.toplevel nodes.app.system.build.demoNext];
      };
      networking.hosts.${nodes.app.networking.primaryIPAddress} = lib.attrValues names;
      environment = {
        systemPackages = [
          tool
          deploy
          secrets
          pkgs.age
          pkgs.curl
          pkgs.jq
          pkgs.nssTools
          pkgs.openssl
          pkgs.python3
          pkgs.sops
          pkgs.ssh-to-age
          (browser "documenso" ../../documenso/functional-browser.py)
          (browser "windmill" ../../windmill-functional/functional-browser.py)
          (browser "vaultwarden" ../../vaultwarden/browser.py)
        ];
        etc = {
          "terrace-rehearsal-ca.pem".source = "${ca}/ca.pem";
          "terrace-demo-load.py".source = ./load.py;
          "windmill-roster".source = import ../../windmill-functional/roster-package.nix {inherit pkgs;};
          "documenso-signing-proof.py".source = ../../documenso/signing-proof.py;
        };
      };
      services.openssh = {
        enable = true;
        hostKeys = [
          {
            type = "ed25519";
            path = "/etc/ssh/ssh_host_ed25519_key";
          }
        ];
        extraConfig = ''
          Match User restic
            ForceCommand internal-sftp
            AllowTcpForwarding no
            PermitTTY no
        '';
      };
      users.users.restic.isNormalUser = true;
      system.activationScripts.demoRepositoryHostKey = ''
        install -d -m 0755 /etc/ssh
        install -m 0600 ${keys}/repository-host /etc/ssh/ssh_host_ed25519_key
        install -m 0644 ${keys}/repository-host.pub /etc/ssh/ssh_host_ed25519_key.pub
      '';
    };
    app = {extendModules, ...}: {
      # The mail sink listens on the container bridge and accepts one synthetic recipient; nothing can leave the guest.
      imports = [sopsModule ../app.nix (import ../rehearsal.nix {inherit ca;}) ../../documenso/mailpit-test.nix];
      virtualisation = {
        memorySize = memoryMiB;
        cores = 6;
        diskSize = 40960;
        # The update's closure lands on the guest's disk, not in its memory.
        writableStoreUseTmpfs = false;
      };
      # As on an installed host; the test disk takes no boot loader, so only its menu is written (deploy-test.nix).
      system.switch.enable = true;
      boot.loader.grub.device = lib.mkOverride 5 "nodev";
      # Names this run in the machine's process, for the wrapper's search for leftovers.
      boot.kernelParams = ["terrace.demo=${runId}"];
      system.build.demoNext = (extendModules {modules = [rebuilt];}).config.system.build.toplevel;
      environment.etc = {
        "terrace-demo-measure.py".source = ./measure.py;
        "documenso-signing-proof.py".source = ../../documenso/signing-proof.py;
      };
      terrace.production = {
        instance = "rehearsal";
        inherit memoryMiB;
        escrowRecipient = public "escrow.pub";
        operatorKeys = [(public "operator.pub")];
        deploy.trustedKeys = [(public "deploy.pub")];
        app = {
          webHostname = names.web;
          cmsHostname = names.cms;
          identityHostname = names.identity;
          identityContract = contract;
          releaseMigrations = release.migrations;
          applications = {
            enable = true;
            documentsHostname = names.documents;
            automationHostname = names.automation;
            vaultHostname = names.vault;
          };
          backup.primary = {
            repository = "sftp:restic@operator:repository";
            knownHosts = "operator ${public "repository-host.pub"}";
          };
        };
      };
      terrace.documenso.identityCaFile = trust;
      terrace.windmill.identityCaFile = trust;
      terrace.vaultwarden.identityCaFile = trust;
      terrace.website = {
        webPackage = release.web;
        cmsPackage = release.cms;
        inherit (release) revision;
      };
    };
  };
  testScript = {nodes, ...}: let
    inherit (nodes.app) terrace services system;
    settings = {
      RUN_ID = runId;
      ESCROW_RECIPIENT = public "escrow.pub";
      KEYS = "${keys}";
      NAMES = lib.attrValues names;
      # Every secret of the app role with the applications, and the rehearsal's own one.
      SECRETS = 26;
      DECLARED_MIB = memoryMiB;
      DISK_GIB = 40;
      BASE = "${system.build.toplevel}";
      NEXT = "${system.build.demoNext}";
      FILE_SETS = lib.attrValues (terrace.backup.media // terrace.backup.extraPaths);
      PG_DIRECTORY = services.postgresql.dataDir;
    };
    closure = pkgs.closureInfo {rootPaths = [system.build.toplevel];};
  in
    lib.concatStrings (lib.mapAttrsToList (name: value: "${name} = ${builtins.toJSON value}\n") settings)
    + "CLOSURE_MIB = int(open('${closure}/total-nar-size').read()) // 1024 // 1024\n"
    + builtins.readFile ./scenario.py;
}
