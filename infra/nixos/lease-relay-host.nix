# Install outputs for one disposable production-profile relay on Hetzner.
{
  disk,
  operatorKeys,
  escrowRecipient,
  deployKeys,
  runCa,
  backupRepository,
  pairStorageRun ? null,
  backupPort,
  backupHostKey,
  wombRevision ? null,
}: let
  installFlake = builtins.getFlake "path:${toString ./.}";
  platform = builtins.getFlake "path:${toString ../../platform}";
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  lib = pkgs.lib;
  hostname = "relay.terrace.invalid";
  paired = pairStorageRun != null;
  # Buildable before the provider allocates an address. Synthetic peers reach
  # Headscale via the private HTTPS path; this DERP address is documentation-only.
  relayIPv4 = "192.0.2.10";
  label = "[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?";
  repository = builtins.match "sftp:[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}@(${label}([.]${label})+):([a-zA-Z0-9_][a-zA-Z0-9_.-]{0,62}/)*relay" backupRepository;
  backupHost = builtins.head repository;
  pinName =
    if backupPort == 22
    then backupHost
    else "[${backupHost}]:${toString backupPort}";
  evaluated = import ./production-config.nix {
    role = "relay";
    inherit wombRevision;
    hardwareModule = {
      imports = [installFlake.nixosModules.hetzner-production-hardware];
      terrace.cloudDisk.device = disk;
    };
    localModule = {
      imports = lib.optional paired ./lease-peer-policy.nix;
      services.openssh.settings = lib.optionalAttrs paired {
        AllowTcpForwarding = "yes";
        GatewayPorts = "no";
        PermitListen = "127.0.0.1:22433";
        PermitOpen = "127.0.0.1:443";
      };
      networking.hostName = "relay";
      networking.hosts."127.0.0.1" = [hostname];
      services.headscale.settings.dns.base_domain = lib.mkForce "nodes.terrace.invalid";
      terrace.production = {
        instance = "rehearsal";
        memoryMiB = 3840;
        inherit operatorKeys escrowRecipient;
        deploy.trustedKeys = deployKeys;
        tls = {
          mode = "manual";
          trustAnchorFile = "${runCa}";
        };
        relay = {
          inherit hostname;
          publicIPv4 = relayIPv4;
          backup.primary = {
            repository = backupRepository;
            port = backupPort;
            knownHosts = "${pinName} ${backupHostKey}";
          };
        };
      };
    };
  };
  build = evaluated.config.system.build;
  installOutputs = {
    schema = 1;
    role = "relay";
    device = disk;
    system = build.toplevel;
    disko = build.diskoScript;
    installer = build.nixos-install;
  };
in
  assert lib.assertMsg (!paired || (builtins.isString pairStorageRun && builtins.match "[a-f0-9]{32}" pairStorageRun != null && backupRepository == "sftp:tr-relay-w-${builtins.substring 0 8 pairStorageRun}@127.0.0.1:repository/relay" && backupPort == 22433)) "Paired relay requires the run-scoped relay account on an unprivileged loopback forward.";
  assert lib.assertMsg (builtins.length deployKeys == 2 && lib.unique deployKeys == deployKeys) "The relay lease requires two distinct deploy public keys.";
  assert lib.assertMsg (repository != null && builtins.stringLength backupRepository <= 512 && builtins.stringLength backupHost <= 253) "The relay backup requires an explicit SFTP user, dotted host and relative path ending in relay.";
  assert lib.assertMsg (builtins.isInt backupPort && (builtins.elem backupPort [22 23] || backupPort >= 1024 && backupPort <= 65535)) "The relay backup port must be 22, 23 or 1024-65535.";
  assert lib.assertMsg (builtins.match "ssh-ed25519 [A-Za-z0-9+/]{68}" backupHostKey != null) "The relay backup host key must be one uncommented ed25519 public key.";
  assert lib.assertMsg (builtins.isPath runCa || lib.isDerivation runCa) "Pass the public relay run CA as a path or a certificate derivation."; {
    inherit evaluated installOutputs;
    install = pkgs.writeText "terrace-lease-relay-install.json" (builtins.toJSON installOutputs + "\n");
  }
