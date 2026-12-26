# The Keycloak realm as a sops-nix template file. Placeholders, never values,
# are passed to the hash-pinned TFC producer, which validates the origins.
{
  pkgs,
  contract,
  webOrigin,
  cmsOrigin,
  placeholders,
  # Optional {documenso, windmill, vaultwarden} = {origin, secret}; the secrets are placeholders too.
  applications ? null,
}: let
  render =
    if applications == null
    then ''
      cp ${./realm-template.ts} producer/realm-template.ts
      bun --no-env-file producer/realm-template.ts "$webOrigin" "$cmsOrigin" "$credentials" >realm.json
    ''
    else ''
      mkdir producer/applications
      cp ${../documenso/client.ts} producer/applications/documenso.ts
      cp ${../windmill/policy.ts} producer/applications/windmill.ts
      cp ${../vaultwarden/policy.ts} producer/applications/vaultwarden.ts
      cp ${./realm-applications.ts} producer/realm-applications.ts
      bun --no-env-file producer/realm-applications.ts "$webOrigin" "$cmsOrigin" "$credentials" "$applications" >realm.json
    '';
  secrets = builtins.attrValues placeholders ++ pkgs.lib.optionals (applications != null) (map (client: client.secret) (builtins.attrValues applications));
in
  pkgs.runCommand "terrace-realm-template.json" ({
      nativeBuildInputs = [pkgs.bun pkgs.jq];
      credentials = builtins.toJSON placeholders;
      secrets = builtins.toJSON secrets;
      inherit webOrigin cmsOrigin;
    }
    // pkgs.lib.optionalAttrs (applications != null) {applications = builtins.toJSON applications;}) ''
    export HOME=$PWD
    cp -r ${contract}/. producer
    chmod -R u+w producer
    ${render}
    # The production realm may never allow registration, carry users, accept
    # plain HTTP or contain anything but the reviewed placeholders as secrets.
    jq -e --argjson expected "$secrets" '
      .registrationAllowed == false and .sslRequired == "all" and (has("users") | not)
      and ([.clients[].secret] | sort) == ($expected | sort)
    ' realm.json >/dev/null
    mv realm.json $out
  ''
