{
  config,
  pkgs,
  ...
}: {
  name = "terrace-womb";
  packages = with pkgs; [git gh glab jq curl openssh kubectl hcloud restic gitleaks pulumi pulumi.pkgs.pulumi-nodejs sops age ssh-to-age];
  languages.javascript = {
    enable = true;
    bun.enable = true;
  };
  languages.python = {
    enable = true;
    uv.enable = true;
  };
  env = {
    CLOUDSDK_CONFIG = "${config.devenv.state}/gcloud";
    PULUMI_HOME = "${config.devenv.state}/pulumi";
    GLAB_CONFIG_DIR = "${config.devenv.state}/glab";
    DOCKER_CONFIG = "${config.devenv.state}/docker";
    REGISTRY_AUTH_FILE = "${config.devenv.state}/containers/auth.json";
  };
  git-hooks.hooks = {
    check-merge-conflicts.enable = true;
    check-added-large-files.enable = true;
    end-of-file-fixer = {
      enable = true;
      # Preserve the mirrored workflow lock byte-for-byte, including its EOF.
      excludes = ["^windmill/" "^platform/windmill-functional/membership-script[.]lock$" "[.]patch$"];
    };
    trim-trailing-whitespace = {
      enable = true;
      # Patch context lines must stay byte for byte.
      excludes = ["^windmill/" "[.]patch$"];
    };
    alejandra.enable = true;
    gitleaks-staged = {
      enable = true;
      name = "secret scan (staged changes, redacted)";
      entry = "env GITLEAKS=${pkgs.gitleaks}/bin/gitleaks ${pkgs.bash}/bin/bash tools/scan-secrets staged";
      pass_filenames = false;
      always_run = true;
    };
  };
  scripts.check-shell.exec = ''
    set -eu
    command -v git >/dev/null
    command -v gh >/dev/null
    command -v glab >/dev/null
    command -v bun >/dev/null
    command -v kubectl >/dev/null
    command -v pulumi >/dev/null
    command -v pulumi-language-nodejs >/dev/null
    test "$CLOUDSDK_CONFIG" = "${config.devenv.state}/gcloud"
    test "$PULUMI_HOME" = "${config.devenv.state}/pulumi"
    test "$GLAB_CONFIG_DIR" = "${config.devenv.state}/glab"
    test -e "${config.devenv.root}/.pre-commit-config.yaml"
    echo "PASS: tools, project-local state, and hooks are available"
  '';
  enterTest = config.scripts.check-shell.exec;
}
