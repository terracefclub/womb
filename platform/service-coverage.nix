{
  lib,
  inventory ? builtins.fromJSON (builtins.readFile ./service-coverage.json),
}: let
  scopeNames = {
    production = ["app" "relay"];
    allServices = ["automation" "gateway" "relay"];
  };
  normalize = value:
    if builtins.isList value
    then lib.sort builtins.lessThan value
    else if builtins.isAttrs value
    then lib.mapAttrs (_: normalize) value
    else value;
  namesWhere = predicate: attrs: lib.attrNames (lib.filterAttrs predicate attrs);
  describe = config: let
    backup = config.terrace.backup;
    modules = removeAttrs config.terrace ["production" "backup"];
  in {
    services = namesWhere (_: options: builtins.isAttrs options && (options.enable or false)) modules;
    backup = {
      targets = namesWhere (_: target: backup.enable && target.enable) backup.targets;
      postgresql = backup.postgresql.databases;
      media = lib.attrNames backup.media;
      files = lib.attrNames backup.extraPaths;
      headscale = backup.headscale.enable;
    };
  };
  checkBindings = role: config: let
    inherit (config) services systemd terrace;
    inherit (terrace.backup) extraPaths;
    enabled = name: services.${name}.enable or false;
    unit = name: systemd.services.${name}.enable or false;
    stateDir = name: "/var/lib/${systemd.services.${name}.serviceConfig.StateDirectory}";
    headscale = services.headscale.settings;
    relayRoot = terrace.backup.headscale.stateDir;
    checks =
      {
        backup = unit "terrace-backup";
        ingress = enabled "nginx";
      }
      // lib.optionalAttrs (role == "app" || role == "gateway") {
        website = unit "terrace-web" && unit "terrace-cms";
        identity = enabled "keycloak" && enabled "postgresql";
        cms-media = terrace.backup.media.website == terrace.website.mediaDirectory;
        cms-outbox = extraPaths.website-outbox == terrace.website.outboxDirectory;
      }
      // lib.optionalAttrs (role == "relay") {
        headscale = enabled "headscale" && headscale.derp.server.enabled;
        headscale-database = headscale.database.type == "sqlite" && headscale.database.sqlite.path == "${relayRoot}/db.sqlite";
        headscale-keys = lib.all (path: builtins.dirOf path == relayRoot) [
          headscale.noise.private_key_path
          headscale.derp.server.private_key_path
        ];
      }
      // lib.optionalAttrs (role == "automation" || role == "gateway") {
        tailnet = enabled "tailscale" && unit "tailscaled";
        tailnet-state = extraPaths.tailnet-state == (stateDir "tailscaled");
      }
      // lib.optionalAttrs (role == "automation") {
        home-assistant = terrace.demos.homeAssistant.enable && enabled "home-assistant";
        home-assistant-state = extraPaths.home-assistant == services.home-assistant.configDir;
        frigate = terrace.demos.frigate.enable && enabled "frigate" && enabled "go2rtc";
        frigate-state = lib.elem "${extraPaths.frigate}:/var/lib/frigate" systemd.services.frigate.serviceConfig.BindPaths;
      }
      // lib.optionalAttrs (role == "gateway") {
        k3s = enabled "k3s";
        documenso-inputs = extraPaths.documenso-inputs == terrace.documenso.inputsDirectory;
        vaultwarden-inputs = extraPaths.vaultwarden-inputs == terrace.vaultwarden.inputsDirectory;
        windmill-inputs = extraPaths.windmill-inputs == terrace.windmill.inputsDirectory;
      }
      // lib.optionalAttrs (role == "app") {
        # Which release was migrated, and which Keycloak accounts Windmill accepts: neither can be derived again.
        applications-state = extraPaths.applications-state == "/var/lib/terrace-applications";
        windmill-bindings = extraPaths.windmill-bindings == terrace.windmill.bindingsDirectory;
      }
      // lib.optionalAttrs (role == "app" || role == "gateway") {
        documenso = unit "terrace-documenso" && terrace.documenso.enableSigning;
        documenso-state = extraPaths.documenso-state == stateDir "terrace-documenso-migrate";
        vaultwarden = enabled "vaultwarden";
        vaultwarden-state = extraPaths.vaultwarden-state == (services.vaultwarden.config.DATA_FOLDER or (stateDir "vaultwarden"));
        windmill = unit "podman-terrace-windmill-server" && unit "podman-terrace-windmill-worker" && terrace.windmill.membershipRuntime;
        windmill-state = extraPaths.windmill-state == stateDir "terrace-windmill-migrate";
      };
  in
    namesWhere (_: passed: !passed) checks;
in {
  check = scope: role: config: let
    expected = inventory.${scope}.${role};
    failures = checkBindings role config;
  in
    assert lib.assertMsg (inventory.schemaVersion == 1 && lib.attrNames inventory == ["allServices" "production" "schemaVersion"]) "Unsupported service coverage schema";
    assert lib.assertMsg (lib.attrNames inventory.${scope} == scopeNames.${scope}) "Service coverage: unexpected role set for ${scope}";
    assert lib.assertMsg (normalize expected == normalize (describe config)) "Service coverage differs for ${scope}/${role}";
    assert lib.assertMsg (failures == []) "Service coverage: ${scope}/${role} has mismatched runtime or backup bindings: ${lib.concatStringsSep ", " failures}"; true;
}
