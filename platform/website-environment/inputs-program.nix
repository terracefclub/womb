# The generator of one environment's private inputs. The website's realm producer runs beside it as `nobody`,
# without capabilities or environment, and returns data only: in a sandbox it is unmerged code.
{
  pkgs,
  contract,
}: let
  producer = pkgs.runCommand "terrace-environment-realm" {} ''
    mkdir $out
    cp -r ${contract}/. $out/
    cp ${./realm.ts} $out/realm.ts
  '';
in "${pkgs.writeShellScript "terrace-environment-inputs" ''
  exec ${pkgs.bun}/bin/bun ${./inputs.ts} "$1" \
    ${pkgs.util-linux}/bin/setpriv --reuid=nobody --regid=nogroup --clear-groups --no-new-privs --inh-caps=-all --bounding-set=-all \
    ${pkgs.bun}/bin/bun ${producer}/realm.ts
''}"
