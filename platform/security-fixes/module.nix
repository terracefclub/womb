# Deployed systems run the same patched libraries as the scanned closures.
{
  config,
  lib,
  pkgs,
  ...
}: {
  # Outside `terrace.`, which lists services for the coverage check.
  options.system.terraceSecurityFixes.enable = lib.mkEnableOption "the patched libraries of platform/security-fixes";

  config = lib.mkMerge [
    # Python's documentation output does not build at the locked nixpkgs and no cache has it. Hosts and test
    # guests need no package documentation.
    {documentation.doc.enable = lib.mkDefault false;}
    (lib.mkIf config.system.terraceSecurityFixes.enable {
      system.replaceDependencies.replacements = (import ./. {inherit pkgs;}).replacements;
      services.k3s.package = (import ./. {inherit pkgs;}).k3s;
    })
  ];
}
