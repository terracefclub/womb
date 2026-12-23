# Two Tailscale clients join the relay module's Headscale and reach each other, directly
# and through the relay's embedded DERP. The relay host is relay-test.nix's.
{
  pkgs,
  module,
}: let
  host = (import ./relay-test.nix {inherit pkgs module;}).nodes.relay;
  certificate = import ./relay-test-certificate.nix {inherit pkgs;};
  peer = {
    imports = [
      (import ./test-system-trust.nix {
        ca = "${certificate}/cert.pem";
        units = ["tailscaled.service"];
      })
    ];
    services.tailscale.enable = true;
  };
in {
  name = "terrace-relay-peers";
  nodes = {
    relay = {
      config,
      lib,
      ...
    }: {
      imports = [host];
      terrace.relay.publicIPv4 = lib.mkForce config.networking.primaryIPAddress;
      terrace.relay.policy = {
        acls = [
          {
            action = "accept";
            src = ["*"];
            dst = ["*:*"];
          }
        ];
      };
    };
    alice = peer;
    bob = peer;
  };
  testScript = ''
    import json

    start_all()
    relay.wait_for_unit("headscale.service")
    relay.wait_for_unit("nginx.service")
    relay.wait_for_open_port(8080)
    relay.succeed("headscale users create peers >/dev/null")
    user = json.loads(relay.succeed("headscale users list -o json"))[0]["id"]
    key = json.loads(relay.succeed(f"headscale preauthkeys create --user {user} --reusable -o json"))["key"]
    for peer in [alice, bob]:
        peer.wait_for_unit("tailscaled.service")
        peer.wait_until_succeeds("curl --fail --silent --max-time 5 https://relay/health")
        peer.succeed(f"tailscale up --login-server https://relay --auth-key {key} --timeout 60s", timeout=90)
    address = bob.succeed("tailscale ip -4").strip()

    with subtest("peer is reachable over the tailnet"):
        alice.wait_until_succeeds(f"ping -c 1 -W 2 {address}", timeout=90)
        relay.succeed("test $(headscale nodes list -o json | jq length) -eq 2")

    with subtest("with the direct path blocked, traffic crosses the relay"):
        # Every direct path is UDP, over either address family; the relay is HTTPS.
        for tool in ["iptables", "ip6tables"]:
            for chain in ["INPUT", "OUTPUT"]:
                alice.succeed(f"{tool} -I {chain} -p udp -j DROP")
        alice.wait_until_succeeds(f"tailscale ping --timeout 5s --c 1 --until-direct=false {address} | grep -F 'via DERP(terrace)'", timeout=120)
        alice.wait_until_succeeds(f"ping -c 1 -W 5 {address}", timeout=90)
  '';
}
