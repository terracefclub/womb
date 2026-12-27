# Evaluation checks of the website environments: refusals that need no VM.
# nix eval --raw --impure --file platform/website-environments-eval-check.nix
let
  platform = builtins.getFlake "path:${toString ./.}";
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  inherit (pkgs) lib;
  hostnames = import ./website-hostnames.nix {domain = "terracefclub.org";};
  bundle = pkgs.runCommand "stand-in" {} "mkdir $out";
  release = {
    web = bundle;
    cms = bundle;
    revision = lib.concatStrings (lib.genList (_: "a") 40);
    node = (import ./website-node.nix {system = "x86_64-linux";}).nodejs.version;
    migrations = [];
    contract = bundle;
  };
  production = {
    kind = "production";
    index = 1;
    inherit release;
  };
  staging = {
    kind = "staging";
    index = 2;
    inherit release;
  };
  host = settings:
    (import "${pkgs.path}/nixos/lib/eval-config.nix" {
      system = null;
      modules = [
        ./website-environments.nix
        {
          nixpkgs.pkgs = pkgs;
          system.stateVersion = "26.05";
          boot.loader.grub.enable = false;
          fileSystems."/" = {
            device = "/dev/null";
            fsType = "ext4";
          };
          terrace.websiteEnvironments = lib.mkMerge [
            {
              enable = true;
            }
            settings
          ];
        }
      ];
    })
    .config;
  failures = settings: map (item: item.message) (lib.filter (item: !item.assertion) (host settings).assertions);
  rejects = text: settings: lib.assertMsg (lib.any (lib.hasInfix text) (failures settings)) "not refused: ${text}";
  both.instances = {
    prod = production;
    inherit staging;
  };
  guest = (host both).containers.prod.config;
  backup = repository: {
    inherit repository;
    knownHosts = "host key";
  };
in
  assert lib.assertMsg (failures both == []) "production and staging were refused: ${toString (failures both)}";
  assert lib.assertMsg (guest.terrace.websiteGateway.webHostname == "prod.terracefclub.org" && !(guest.terrace.websiteGateway.extraHeaders ? X-Robots-Tag)) "production must be prod.terracefclub.org and indexable";
  assert rejects "must not share a host with production" (lib.recursiveUpdate both {sandboxes.enable = true;});
  assert lib.assertMsg (failures {
      instances = {inherit staging;};
      sandboxes.enable = true;
    }
    == []) "staging with sandboxes was refused";
  assert rejects "own network index" {
    instances = {
      inherit production;
      staging = staging // {index = 1;};
    };
  };
  assert rejects "Only one website environment can be production" {
    instances = {
      inherit production;
      other = production // {index = 3;};
    };
  };
  assert rejects "short hostname labels" {instances.www = production;};
  assert rejects "need egressInterface" {instances.staging = staging // {backup = backup "sftp:a@b:c";};};
  assert rejects "needs nameservers" {
    egressInterface = "eth0";
    instances.staging = staging // {backup = backup "sftp:a@b:c";};
  };
  assert rejects "own backup repository" {
    egressInterface = "eth0";
    instances = {
      production = production // {backup = backup "sftp:a@b:c";};
      staging = staging // {backup = backup "sftp:a@b:c";};
    };
  };
  assert rejects "need acceptTerms" {
    instances = {inherit staging;};
    certificates.automatic = true;
  };
  assert rejects "needs dnsProvider" {
    sandboxes.enable = true;
    certificates = {
      automatic = true;
      acceptTerms = true;
      contact = "tls@example.net";
    };
  };
  assert rejects "must carry no other environment" {
    instances = {inherit staging;};
    sandboxes.enable = true;
    sandboxes.ciKeys = ["ssh-ed25519 AAAA ci"];
  };
  # Nothing opens port 80 or watches the host until it is asked to.
  assert lib.assertMsg (!(host both).terrace.monitor.enable && !(builtins.elem 80 (host both).networking.firewall.allowedTCPPorts)) "monitoring and ACME must be off by default";
  assert lib.assertMsg (lib.all (lib.hasPrefix "restrict,command=\"/run/current-system/sw/bin/terrace-sandbox gate\" ")
    (host {
      sandboxes.enable = true;
      sandboxes.ciKeys = ["ssh-ed25519 AAAA ci"];
    }).users.users.terrace-sandbox-ci.openssh.authorizedKeys.keys) "CI keys must be restricted";
  # The key's account is not root and can start one program, no shell of root's and no Nix trust.
  assert let
    machine = host {
      sandboxes.enable = true;
      sandboxes.ciKeys = ["ssh-ed25519 AAAA ci"];
    };
    rules = lib.filter (rule: rule.users == ["terrace-sandbox-ci"]) machine.security.sudo.extraRules;
  in
    lib.assertMsg (machine.users.users.root.openssh.authorizedKeys.keys
      == []
      && machine.users.users.terrace-sandbox-ci.extraGroups == []
      && map (rule: map (command: command.command) rule.commands) rules == [["/run/current-system/sw/bin/terrace-sandbox-request"]]
      && machine.nix.settings.trusted-users == ["root"]) "a CI key must reach one privileged program only";
  # Unmerged code never sits below the environments' domain, and no certificate is ordered for the placeholder.
  assert lib.assertMsg (hostnames.sandbox 7
    == {
      web = "pr-7.terrace-sandboxes.example";
      cms = "cms-pr-7.terrace-sandboxes.example";
      identity = "id-pr-7.terrace-sandboxes.example";
    }) "sandboxes must default to a separate domain";
  assert rejects "own registrable domain" {
    instances = {inherit staging;};
    sandboxDomain = "sandbox.terracefclub.org";
  };
  assert rejects "own registrable domain" {
    instances = {inherit staging;};
    sandboxDomain = "terracefclub.org";
  };
  assert rejects "the default is a placeholder" {
    sandboxes.enable = true;
    certificates = {
      automatic = true;
      acceptTerms = true;
      contact = "tls@example.net";
      dnsProvider = "example";
      dnsEnvironmentFile = "/var/lib/dns.env";
    };
  };
  # The sandbox machine of tools/website-sandbox evaluates.
  assert lib.hasSuffix ".drv" (import ./website-sandbox-host.nix {}).drvPath; "Website environment evaluation checks passed: 20.\n"
