# The inputs generator with the realm producer beside it.
{
  pkgs,
  contract,
}: let
  source = pkgs.runCommand "terrace-environment-inputs" {} ''
    mkdir $out
    cp -r ${contract}/. $out/
    cp ${./inputs.ts} $out/inputs.ts
  '';
in "${pkgs.bun}/bin/bun ${source}/inputs.ts"
