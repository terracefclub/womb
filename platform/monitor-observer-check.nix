# Two VMs: a watched host and the separate observer with a synthetic
# destination. A stopped service and a powered-off host both have to reach the
# destination (docs/monitor-host.md). No live receiver.
let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  # Synthetic material for this test only.
  fixture = pkgs.runCommand "monitor-observer-fixture" {nativeBuildInputs = [pkgs.openssl];} ''
    mkdir -p $out
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj /CN=fixture-ca -keyout ca.key -out $out/ca.pem \
      -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj /CN=observer -CA $out/ca.pem -CAkey ca.key \
      -keyout $out/key.pem -out $out/cert.pem -addext basicConstraints=CA:FALSE \
      -addext subjectAltName=DNS:observer -addext extendedKeyUsage=serverAuth
    openssl rand -hex 32 >$out/token
  '';
  sink = pkgs.writeShellScript "synthetic-destination" ''
    { ${pkgs.coreutils}/bin/cat; echo; } >>/var/lib/terrace-monitor-observer/destination.jsonl
  '';
in
  pkgs.testers.runNixOSTest {
    name = "terrace-monitor-observer";
    nodes = {
      observer = {
        imports = [./monitor-observer.nix];
        systemd.tmpfiles.rules = [
          "d /var/lib/observer-inputs 0700 root root -"
          "d /var/lib/observer-inputs/tokens 0700 root root -"
          "C /var/lib/observer-inputs/tokens/app 0600 root root - ${fixture}/token"
          "C /var/lib/observer-inputs/key.pem 0600 root root - ${fixture}/key.pem"
        ];
        terrace.monitorObserver = {
          enable = true;
          openFirewall = true;
          certificateFile = "${fixture}/cert.pem";
          keyFile = "/var/lib/observer-inputs/key.pem";
          tokenDirectory = "/var/lib/observer-inputs/tokens";
          maxAge = 20;
          interval = 2;
          notifyCommand = "${sink}";
        };
      };
      app = {nodes, ...}: {
        imports = [./monitor.nix];
        services.nginx.enable = true;
        systemd.tmpfiles.rules = [
          "d /var/lib/monitor-inputs 0700 root root -"
          "C /var/lib/monitor-inputs/ca.pem 0600 root root - ${fixture}/ca.pem"
          "C /var/lib/monitor-inputs/token 0600 root root - ${fixture}/token"
          "C /var/lib/monitor-inputs/delivery.json 0600 root root - ${pkgs.writeText "delivery.json" (builtins.toJSON {
            schema = 1;
            host = "observer";
            address = nodes.observer.networking.primaryIPAddress;
            port = 9444;
            caFile = "/var/lib/monitor-inputs/ca.pem";
            bearerFile = "/var/lib/monitor-inputs/token";
          })}"
        ];
        terrace.monitor = {
          enable = true;
          units = ["nginx"];
          interval = "3s";
          deliveryConfig = "/var/lib/monitor-inputs/delivery.json";
          heartbeat = true;
        };
      };
    };
    testScript = ''
      import json

      def destination():
          raw = observer.succeed("cat /var/lib/terrace-monitor-observer/destination.jsonl 2>/dev/null || true")
          return [(e["source"], e["subject"], e["phase"]) for e in map(json.loads, raw.split())]

      def arrives(event, count=1):
          with observer.nested(f"destination receives {event}"):
              retry(lambda _: destination().count(event) >= count, timeout_seconds=180)

      start_all()
      observer.wait_for_unit("terrace-monitor-observer.service")
      observer.wait_for_open_port(9444)
      app.wait_for_unit("nginx.service")
      observer.wait_until_succeeds("test -s /var/lib/terrace-monitor-observer/app.heartbeat", timeout=120)

      with subtest("a healthy host is quiet"):
          observer.sleep(30)
          assert destination() == [], destination()

      with subtest("a stopped service reaches the destination once"):
          app.succeed("systemctl stop nginx.service")
          arrives(("evaluate", "unit/nginx", "opened"))
          app.succeed("systemctl start nginx.service")
          arrives(("evaluate", "unit/nginx", "recovered"))
          assert destination().count(("evaluate", "unit/nginx", "opened")) == 1, destination()

      with subtest("a silent host is reported by the observer and recovers"):
          app.crash()
          arrives(("watch", "checker-heartbeat", "opened"))
          app.start()
          arrives(("watch", "checker-heartbeat", "recovered"))
    '';
  }
