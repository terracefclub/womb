{tfcSource}: let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  contract = import ./test-identity-contract.nix {inherit pkgs tfcSource;};
  candidate = import ./documenso/source;
  sourceCandidate = {
    image = "terrace/documenso-source:${candidate.version}";
    imageFile = candidate.image;
  };
in
  pkgs.testers.runNixOSTest (import ./documenso-functional-test.nix {inherit pkgs contract sourceCandidate;})
