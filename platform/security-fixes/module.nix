# Deployed systems run the same patched libraries as the scanned closures.
{
  config,
  lib,
  pkgs,
  ...
}: {
  options.terrace.securityFixes.enable = lib.mkEnableOption "the patched libraries of platform/security-fixes";

  config = lib.mkIf config.terrace.securityFixes.enable {
    system.replaceDependencies.replacements = (import ./. {inherit pkgs;}).replacements;
  };
}
