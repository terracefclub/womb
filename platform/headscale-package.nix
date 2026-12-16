# Adapted from the nixpkgs headscale 0.29.8 recipe. Keep the source and Go
# dependency hashes together until the locked nixpkgs provides this release.
{pkgs}: let
  inherit (pkgs) lib;
in
  pkgs.buildGo127Module (finalAttrs: {
    pname = "headscale";
    version = "0.29.8";

    src = pkgs.fetchFromGitHub {
      owner = "juanfont";
      repo = "headscale";
      tag = "v${finalAttrs.version}";
      hash = "sha256-hb57o443dOI0PL0BiatIO0LjvjH5dOgjPXGNLCg8p0c=";
    };

    vendorHash = "sha256-ADl65VpgS3uKYX0dYkRPPKcOelD9sJdwlq+CA0eA7Nk=";

    postPatch = ''
      substituteInPlace hscontrol/types/version.go \
        --replace-fail 'Version:   "dev"' 'Version: "${finalAttrs.version}"' \
        --replace-fail 'Commit:    "unknown"' 'Commit: "${finalAttrs.src.tag}"'
    '';

    subPackages = ["cmd/headscale"];
    nativeBuildInputs = [pkgs.installShellFiles];
    nativeCheckInputs = [pkgs.libredirect.hook pkgs.postgresql];
    checkFlags = ["-short"];

    preCheck = lib.optionalString pkgs.stdenv.hostPlatform.isDarwin ''
      export NIX_REDIRECTS=/etc/protocols=${pkgs.iana-etc}/etc/protocols:/etc/services=${pkgs.iana-etc}/etc/services
    '';

    postInstall = lib.optionalString (pkgs.stdenv.buildPlatform.canExecute pkgs.stdenv.hostPlatform) ''
      installShellCompletion --cmd headscale \
        --bash <($out/bin/headscale completion bash) \
        --fish <($out/bin/headscale completion fish) \
        --zsh <($out/bin/headscale completion zsh)
    '';

    meta = {
      homepage = "https://github.com/juanfont/headscale";
      changelog = "https://github.com/juanfont/headscale/releases/tag/v${finalAttrs.version}";
      description = "Open source, self-hosted implementation of the Tailscale control server";
      license = lib.licenses.bsd3;
      mainProgram = "headscale";
    };
  })
