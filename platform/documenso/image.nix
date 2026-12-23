{
  pkgs,
  pinFile ? ./image.json,
}: let
  pin = builtins.fromJSON (builtins.readFile pinFile);
in
  pkgs.dockerTools.pullImage {
    inherit (pin) imageName imageDigest sha256;
    finalImageName = pin.imageName;
    finalImageTag = pin.version;
    os = "linux";
    arch = "amd64";
  }
