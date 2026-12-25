{
  pkgs,
  tfcSource,
  # Each release pin names its own producer files (`identity`), so staging and production move apart.
  # Production passes website-release-prod.json's, a sandbox its unmerged source's own hashes.
  pins ? (builtins.fromJSON (builtins.readFile ./website-release.json)).identity,
}: let
  # The reviewed, secret-free TFC realm producer: exactly the files pinned in
  # the release pin. Nothing else from the checkout, and no secret, enters the store.
  checked = relative: let
    path = tfcSource + "/" + relative;
  in
    if builtins.hashFile "sha256" path != pins.${relative}
    then throw "The identity contract requires the reviewed TFC producer sources of that release (`identity` in its pin)."
    else
      builtins.path {
        inherit path;
        name = builtins.baseNameOf relative;
      };
in
  pkgs.runCommand "terrace-identity-contract" {} (pkgs.lib.concatStrings (pkgs.lib.mapAttrsToList (relative: _: ''
      mkdir -p $out/${builtins.dirOf relative}
      cp ${checked relative} $out/${relative}
    '')
    pins))
