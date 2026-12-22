# VM proof that every service of the production roles raises and clears an alert
# through the real timer, evaluator, delivery and receiver (docs/monitor-host.md).
# Services are stand-ins carrying the production unit names; no live receiver.
let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  inherit (pkgs) lib;
  # The writers of both roles (platform/production/app.nix and relay.nix).
  # infra/nixos/production-eval-check.nix holds the module to the real lists.
  services = ["postgresql" "keycloak" "nginx" "terrace-cms" "terrace-web" "headscale"];
  receiver = pkgs.runCommand "monitor-receiver" {} ''
    mkdir -p "$out"
    cp ${../tools/https_probe.py} "$out/https_probe.py"
    cp ${../tools/monitor_capacity.py} "$out/monitor_capacity.py"
    cp ${../tools/monitor_incidents.py} "$out/monitor_incidents.py"
    cp ${../tools/monitor_receive.py} "$out/monitor_receive.py"
    cp ${./monitor-fixture.py} "$out/fixture.py"
  '';
in
  pkgs.testers.runNixOSTest {
    name = "terrace-monitor";
    nodes.machine = {
      imports = [./monitor.nix];
      virtualisation = {
        memorySize = 1024;
        cores = 2;
        diskSize = 4096;
      };
      environment.systemPackages = [pkgs.openssl pkgs.sqlite];
      terrace.monitor = {
        enable = true;
        name = "app";
        units = services;
        interval = "3s";
        healthCommand = "${pkgs.writeShellScript "health" ''exit "$(cat /run/health-exit 2>/dev/null || echo 0)"''}";
        deliveryConfig = "/var/lib/monitor-fixture/delivery.json";
      };
      systemd.services =
        lib.genAttrs services (_: {
          wantedBy = ["multi-user.target"];
          serviceConfig.ExecStart = "${pkgs.coreutils}/bin/sleep infinity";
        })
        // {
          # A job outside the declared list, for the failed-unit catch-all.
          stray-job.serviceConfig = {
            Type = "oneshot";
            ExecStart = "${pkgs.coreutils}/bin/false";
          };
          monitor-receiver = {
            wantedBy = [];
            serviceConfig.ExecStart = "${pkgs.python3}/bin/python3 -B ${receiver}/fixture.py";
            environment.PYTHONPATH = "${receiver}";
          };
        };
    };
    testScript = ''
      import json

      services = ${builtins.toJSON services}
      base = "/var/lib/monitor-fixture"

      def events():
          query = "select payload from accepted_events order by cast(substr(event_id, instr(event_id, 'evaluate:') + 9) as integer)"
          # Never let sqlite3 create the ledger: the receiver refuses a file it did not make.
          raw = machine.succeed(f'test ! -e {base}/events.sqlite || sqlite3 -readonly {base}/events.sqlite "{query}" 2>/dev/null || true')
          return [(e["phase"], e["subject"], e["reason"]) for e in map(json.loads, raw.splitlines())]

      def expect(*wanted):
          seen = len(history)
          with machine.nested(f"await {wanted}"):
              retry(lambda _: len(events()) >= seen + len(wanted), timeout_seconds=90)
          # Two further cycles: a continuing condition must not repeat its event.
          machine.sleep(7)
          new = events()[seen:]
          assert sorted(new) == sorted(wanted), f"expected {wanted}, got {new}"
          history.extend(new)

      history = []
      machine.wait_for_unit("multi-user.target")
      machine.succeed(
          f"mkdir -m 700 {base} && cd {base} && umask 077 && "
          "openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=fixture-ca -keyout ca.key -out ca.pem "
          "-addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign && "
          "openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=receiver -CA ca.pem -CAkey ca.key "
          "-keyout server.key -out server.pem -addext basicConstraints=CA:FALSE "
          "-addext subjectAltName=DNS:receiver -addext extendedKeyUsage=serverAuth && "
          "openssl rand -hex 32 > bearer && "
          "printf '%s' '{\"schema\":1,\"host\":\"receiver\",\"address\":\"127.0.0.1\",\"port\":9444,"
          "\"caFile\":\"/var/lib/monitor-fixture/ca.pem\",\"bearerFile\":\"/var/lib/monitor-fixture/bearer\"}' > delivery.json"
      )
      machine.succeed("systemctl start monitor-receiver.service")
      machine.wait_for_open_port(9444)
      for service in services:
          machine.wait_for_unit(f"{service}.service")

      with subtest("a healthy host raises nothing"):
          machine.wait_until_succeeds("test -s /var/lib/terrace-monitor/check.state", timeout=60)
          machine.sleep(10)
          assert events() == [], events()

      for service in services:
          with subtest(f"{service}: stopped, then recovered"):
              machine.succeed(f"systemctl stop {service}.service")
              expect(("opened", f"unit/{service}", "unit_inactive"))
              machine.succeed(f"systemctl start {service}.service")
              expect(("recovered", f"unit/{service}", "healthy"))
          with subtest(f"{service}: crashed"):
              machine.succeed(f"systemctl kill --signal=KILL {service}.service")
              expect(("opened", f"unit/{service}", "unit_failed"), ("opened", "unit/failed-units", "unit_failed"))
              machine.succeed(f"systemctl reset-failed {service}.service && systemctl start {service}.service")
              expect(("recovered", f"unit/{service}", "healthy"), ("recovered", "unit/failed-units", "healthy"))

      with subtest("a failed job outside the list"):
          machine.fail("systemctl start stray-job.service")
          expect(("opened", "unit/failed-units", "unit_failed"))
          machine.succeed("systemctl reset-failed stray-job.service")
          expect(("recovered", "unit/failed-units", "healthy"))

      with subtest("host health failure"):
          machine.succeed("echo 1 > /run/health-exit")
          expect(("opened", "host-health", "host_failed"))
          machine.succeed("echo 0 > /run/health-exit")
          expect(("recovered", "host-health", "healthy"))

      with subtest("an alert raised while the receiver is down is delivered later"):
          machine.succeed("systemctl stop monitor-receiver.service")
          queued = "grep -o '\"subject\":\"unit/nginx\"' /var/lib/terrace-monitor/check.state | wc -l"
          machine.succeed("systemctl stop nginx.service")
          machine.wait_until_succeeds(f'test "$({queued})" = 1', timeout=60)
          machine.succeed("systemctl start nginx.service")
          machine.wait_until_succeeds(f'test "$({queued})" = 2', timeout=60)
          machine.sleep(7)
          assert events() == history, events()
          machine.succeed("systemctl start monitor-receiver.service")
          expect(("opened", "unit/nginx", "unit_inactive"), ("recovered", "unit/nginx", "healthy"))

      with subtest("state is private"):
          machine.succeed("test \"$(stat -c %a:%U /var/lib/terrace-monitor/check.state)\" = 600:root")
    '';
  }
