# The container system of one pull request's sandbox, with the manifest that
# `terrace-sandbox` checks before starting it.
{
  pkgs,
  release,
  contract,
  pullRequest,
  privateCA ? false,
  domain ? "terracefclub.org",
  sandboxDomain ? "terrace-sandboxes.example",
}: let
  hostnames = (import ./website-hostnames.nix {inherit domain sandboxDomain;}).sandbox pullRequest;
  manifest = pkgs.writeText "terrace-sandbox.json" (builtins.toJSON {
    inherit pullRequest hostnames;
    inherit (release) revision;
  });
in
  (import "${pkgs.path}/nixos/lib/eval-config.nix" {
    system = null;
    modules = [
      ./website-environment.nix
      {
        nixpkgs.pkgs = pkgs;
        terrace.websiteEnvironment = {
          kind = "sandbox";
          label = "pr-${toString pullRequest}";
          inherit hostnames release contract privateCA;
          # The router's side of every sandbox network (website-sandbox/terrace_sandbox.py).
          gatewayNetwork = "10.231.0.0/16";
        };
        system.systemBuilderCommands = "cp ${manifest} $out/terrace-sandbox.json";
      }
    ];
  })
  .config
  .system
  .build
  .toplevel
