{
  tfcSource,
  runId,
  # Public half of an external SFTP target as JSON. Null uses the store guest.
  offsiteStore ? "null",
}: let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  contract = import ./test-identity-contract.nix {inherit pkgs tfcSource;};
  documenso = import ./documenso/source;
in
  assert builtins.match "[a-f0-9]{32}" runId != null;
    pkgs.testers.runNixOSTest (import ./nix-migration/test.nix {
      inherit pkgs contract runId;
      offsite = builtins.fromJSON offsiteStore;
      candidates = {
        documenso = {
          image = "terrace/documenso-source:${documenso.version}";
          imageFile = documenso.image;
        };
        windmill = (import ./windmill/source).image;
        webVault = import ./vaultwarden/web-source.nix;
      };
    })
