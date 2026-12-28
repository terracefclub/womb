# One root per deployed service, taken from the platform's locked nixpkgs and
# the same recipes the modules use. Input of tools/service-scan.py.
# Windmill and Documenso have their own source audits. The Vaultwarden web vault
# is static files with no runtime closure: tools/service-scan.py scans the npm
# lockfile of its source instead (tools/webvault-audit.py).
# beforeRewrite gives each root without platform/security-fixes: a rewritten
# store path carries no version, so the audit reads versions from the original.
{beforeRewrite ? false}: let
  platform = builtins.getFlake (toString ../platform);
  system = "x86_64-linux";
  pkgs = import platform.inputs.nixpkgs {
    inherit system;
    config = {};
    overlays = [];
  };
  # Home Assistant, Frigate and go2rtc are composed by their NixOS modules.
  demos =
    (platform.inputs.nixpkgs.lib.nixosSystem {
      inherit system;
      modules = [
        ../platform/demos.nix
        {
          terrace.demos.enable = true;
          system.stateVersion = "26.05";
        }
      ];
    }).config.services;
  vaultwarden = import ../platform/vaultwarden/release.nix {inherit pkgs;};
  # What platform/security-fixes rewrites on a deployed system.
  fixed =
    if beforeRewrite
    then drv: drv
    else (import ../platform/security-fixes {inherit pkgs;}).patch;
in {
  keycloak = fixed pkgs.keycloak;
  nginx = fixed pkgs.nginx;
  openssh = fixed pkgs.openssh;
  restic = fixed pkgs.restic;
  tailscale = fixed pkgs.tailscale;
  # K3s is rewritten inside (platform/security-fixes), not by the system-wide rewrite.
  k3s =
    if beforeRewrite
    then pkgs.k3s
    else (import ../platform/security-fixes {inherit pkgs;}).k3s;
  podman = fixed pkgs.podman;
  postgresql = fixed pkgs.postgresql_18;
  # The website runtime has its own nixpkgs pin, patched from that revision.
  node = let
    website = import ../platform/website-node.nix {inherit system;};
  in
    if beforeRewrite
    then website.nodejs
    else (import ../platform/security-fixes {inherit (website) pkgs;}).patch website.nodejs;
  headscale = fixed (import ../platform/headscale-package.nix {inherit pkgs;});
  vaultwarden = fixed vaultwarden.server;
  webvault = import ../platform/vaultwarden/web-source.nix;
  # The package the unit runs, with the configured components' dependencies.
  home-assistant = fixed demos.home-assistant.finalPackage;
  # The Frigate module rebuilds nginx with extra modules.
  nginx-frigate = fixed (pkgs.nginx.override {modules = pkgs.nginx.modules ++ demos.nginx.additionalModules;});
  # Frigate and go2rtc run ffmpeg from their settings, outside their closures.
  ffmpeg-frigate = fixed demos.frigate.settings.ffmpeg.path;
  ffmpeg-go2rtc = fixed (dirOf (dirOf demos.go2rtc.settings.ffmpeg.bin));
  frigate = fixed demos.frigate.package;
  go2rtc = fixed demos.go2rtc.package;
  sops-install-secrets = fixed platform.inputs.sops-nix.packages.${system}.sops-install-secrets;
}
