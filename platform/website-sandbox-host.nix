# The bounded virtual machine that hosts sandboxes until real hosting exists.
# Started and stopped only by tools/website-sandbox, which passes an SSH key, a
# host key and a disposable certificate through the shared directory.
# It runs the same website-environments.nix a real sandbox host would.
{
  max ? "2",
  memory ? "12288",
  cores ? "4",
  sandboxDomain ? "terrace-sandboxes.example",
  # A stand-in for a hosted machine (website-sandbox-hosted-check): it builds what CI uploads.
  hosted ? "false",
}: let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
in
  (import "${pkgs.path}/nixos/lib/eval-config.nix" {
    system = null;
    modules = [
      "${pkgs.path}/nixos/modules/virtualisation/qemu-vm.nix"
      ./website-environments.nix
      {nixpkgs.pkgs = pkgs;}
      ({pkgs, ...}: {
        system.stateVersion = "26.05";
        networking.hostName = "terrace-sandbox-host";
        documentation.enable = false;
        virtualisation = {
          memorySize = builtins.fromJSON memory;
          cores = builtins.fromJSON cores;
          diskSize = 24576;
          graphics = false;
          # Sandbox systems are built on the builder while this machine runs. A hosted
          # machine has its own store and builds them itself.
          mountHostNixStore = !builtins.fromJSON hosted;
          useNixStoreImage = builtins.fromJSON hosted;
          writableStore = builtins.fromJSON hosted;
          writableStoreUseTmpfs = false;
          # Files in a Nix store are dated 1; this image dates them 0, and Keycloak refuses to start
          # when the date of a provider differs from the one it was built with.
          host.pkgs = pkgs.lib.mkForce (pkgs
            // {
              erofs-utils = pkgs.writeShellScriptBin "mkfs.erofs" ''
                previous= arguments=()
                for argument; do
                  if [[ $previous == -T && $argument == 0 ]]; then argument=1; fi
                  arguments+=("$argument") previous=$argument
                done
                exec ${pkgs.erofs-utils}/bin/mkfs.erofs "''${arguments[@]}"
              '';
            });
        };
        # Short-lived, and otherwise the builder's store.
        nix.gc.automatic = false;
        terrace.websiteEnvironments = {
          enable = true;
          inherit sandboxDomain;
          sandboxes = {
            enable = true;
            max = builtins.fromJSON max;
            # The check replaces this stand-in with the key it makes.
            ciKeys = pkgs.lib.optional (builtins.fromJSON hosted) "ssh-ed25519 AAAA stand-in";
          };
        };
        services.openssh = {
          enable = true;
          hostKeys = [];
          extraConfig = "HostKey /run/terrace-sandbox-host/host_key";
          settings.PasswordAuthentication = false;
          settings.PermitRootLogin = "prohibit-password";
          authorizedKeysFiles = ["/run/terrace-sandbox-host/authorized_keys.%u"];
        };
        systemd.services.terrace-sandbox-host-inputs = {
          requiredBy = ["sshd.service"];
          before = ["sshd.service"];
          after = ["systemd-tmpfiles-setup.service"];
          unitConfig.RequiresMountsFor = "/tmp/shared";
          path = [pkgs.coreutils];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
            RuntimeDirectory = "terrace-sandbox-host";
          };
          script = ''
            install -m 0600 /tmp/shared/host_key /run/terrace-sandbox-host/
            install -m 0600 /tmp/shared/authorized_keys /run/terrace-sandbox-host/authorized_keys.root
            install -d -m 0700 /var/lib/terrace-environments/sandbox-tls
            install -m 0400 /tmp/shared/{ca,cert,key}.pem /var/lib/terrace-environments/sandbox-tls/
          '';
        };
      })
    ];
  })
  .config
  .system
  .build
  .vm
