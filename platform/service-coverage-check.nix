# Evaluate the real all-services fixture's coverage with release stand-ins.
# This does not evaluate the VM driver or build the test systems.
let
  platform = builtins.getFlake "path:${toString ./.}";
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  inherit (pkgs) lib;
  stub = pkgs.writeText "service-coverage-eval-only" "";
  pin = builtins.fromJSON (builtins.readFile ./website-release.json);
  test = pkgs.testers.runNixOSTest (import ./full/test.nix {
    inherit pkgs;
    release = {
      web = stub;
      cms = stub;
      inherit (pin) revision;
    };
    contract = stub;
    runId = "00000000000000000000000000000000";
    withDocumenso = true;
    withRelayPeers = true;
    withDocumensoSigning = true;
    withApplications = true;
  });
  inherit (test.nodes) gateway automation relay;
  coverage = import ./service-coverage.nix {inherit lib;};
  inventory = builtins.fromJSON (builtins.readFile ./service-coverage.json);
  alteredInventoryFails = change: let
    altered = import ./service-coverage.nix {
      inherit lib;
      inventory = change;
    };
  in
    !(builtins.tryEval (altered.check "allServices" "gateway" gateway)).success;
  rejects = role: config: overrides:
    !(builtins.tryEval (coverage.check "allServices" role (lib.recursiveUpdate config overrides))).success;
in
  assert coverage.check "allServices" "gateway" gateway;
  assert coverage.check "allServices" "automation" automation;
  assert coverage.check "allServices" "relay" relay;
  assert alteredInventoryFails (inventory // {allServices = removeAttrs inventory.allServices ["relay"];});
  assert alteredInventoryFails (lib.recursiveUpdate inventory {
    allServices.gateway.backup.files = lib.remove "website-outbox" inventory.allServices.gateway.backup.files;
  });
  assert rejects "gateway" gateway {terrace.backup.extraPaths.website-outbox = "/coverage-test/wrong-outbox";};
  assert rejects "relay" relay {services.headscale.settings.database.sqlite.path = "/coverage-test/wrong.sqlite";};
  assert rejects "automation" automation {services.home-assistant.enable = false;};
  assert rejects "automation" automation {services.frigate.enable = false;}; "PASS: all-services coverage and six rejected mutations"
