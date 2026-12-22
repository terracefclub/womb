# Alerts proven against the real services: each service's own VM test runs to
# the end with monitoring switched on, then every unit of that service is
# stopped and restarted and must open and clear its own incident
# (docs/monitor-host.md). Select one with `-A <name>` or platform/monitor-services-check.
{
  webArchive ? null,
  cmsArchive ? null,
  tfcSource ? null,
}: let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  inherit (pkgs) lib;
  catalogue = import ./monitor-units.nix;

  probe = machine: units: ''

    # Monitoring probe
    import json as monitor_json
    ${machine}.succeed("${"systemctl start " + lib.concatMapStringsSep " " (unit: "${unit}.service") units}")

    def monitor_active():
        state = ${machine}.succeed("cat /var/lib/terrace-monitor/check.state")
        return set(monitor_json.loads(state)["active"])

    def monitor_wait(subject, firing):
        with ${machine}.nested(f"monitor: {subject} firing={firing}"):
            retry(lambda _: (subject in monitor_active()) == firing, timeout_seconds=900)

    monitor_units = ${builtins.toJSON units}
    ${machine}.wait_until_succeeds("test -s /var/lib/terrace-monitor/check.state", timeout=120)
    for monitor_unit in monitor_units:
        monitor_wait("unit/" + monitor_unit, False)
    for monitor_unit in monitor_units:
        with subtest(f"monitor alerts for the real {monitor_unit}"):
            ${machine}.succeed(f"systemctl stop {monitor_unit}.service")
            monitor_wait("unit/" + monitor_unit, True)
            # Dependents stop with it; start the whole set again.
            ${machine}.succeed("${"systemctl start " + lib.concatMapStringsSep " " (unit: "${unit}.service") units}")
            for monitor_other in monitor_units:
                monitor_wait("unit/" + monitor_other, False)
  '';

  # `restore` returns a test that ends with the service switched off to its
  # booted configuration before the probe.
  monitoredAfter = restore: test: machine: units: let
    original = test.nodes.${machine};
  in
    pkgs.testers.runNixOSTest (test
      // {
        name = "${test.name}-monitored";
        nodes =
          test.nodes
          // {
            ${machine} = args: {
              imports = [original ./monitor.nix];
              terrace.monitor = {
                enable = true;
                interval = "5s";
              };
              # One line switched monitoring on; this pins what that line must cover.
              assertions = [
                {
                  # A specialisation that switches the service off watches nothing of it.
                  assertion =
                    args.config.terrace.monitor.serviceUnits
                    == []
                    || lib.subtractLists args.config.terrace.monitor.units units == [];
                  message = "terrace.monitor does not list every unit of ${test.name}";
                }
              ];
            };
          };
        testScript = test.testScript + restore + probe machine units;
      });
  monitored = monitoredAfter "";
  module = path: import path;
in
  {
    identity =
      monitored (import ./identity-test.nix {
        inherit pkgs;
        module = module ./identity.nix;
      }) "identity"
      catalogue.identity;
    vaultwarden = monitored (import ./vaultwarden-test.nix {inherit pkgs;}) "server" catalogue.vaultwarden;
    relay =
      monitored (import ./relay-test.nix {
        inherit pkgs;
        module = module ./relay.nix;
      }) "relay"
      catalogue.relay;
    demos =
      monitoredAfter ''
        server.succeed("/run/booted-system/bin/switch-to-configuration test >&2")
      '' (import ./demos-test.nix {
        inherit pkgs;
        module = module ./demos.nix;
      }) "server" (catalogue.homeAssistant ++ catalogue.frigate);
    single-node =
      monitored (import ./test.nix {
        inherit pkgs;
        module = module ./single-node.nix;
      }) "server"
      catalogue.singleNode;
    documenso =
      monitored (import ./documenso-test.nix {
        inherit pkgs;
        module = module ./documenso.nix;
      }) "documents"
      catalogue.documenso;
  }
  // lib.optionalAttrs (webArchive != null && cmsArchive != null) {
    website =
      monitored (import ./website-test.nix {
        inherit pkgs;
        module = module ./website.nix;
        release = import ./website-release.nix {inherit pkgs webArchive cmsArchive;};
      }) "source"
      catalogue.website;
  }
  // lib.optionalAttrs (tfcSource != null) {
    windmill =
      monitored (import ./windmill-test.nix {
        inherit pkgs;
        contract = import ./test-identity-contract.nix {inherit pkgs tfcSource;};
      }) "host"
      catalogue.windmill;
  }
