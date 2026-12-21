let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  tools = pkgs.runCommand "monitor-heartbeat-tools" {} ''
    mkdir -p "$out/tools"
    cp ${../tools/https_probe.py} "$out/tools/https_probe.py"
    cp ${../tools/monitor-heartbeat-openssl.cnf} "$out/tools/monitor-heartbeat-openssl.cnf"
    cp ${../tools/monitor_capacity.py} "$out/tools/monitor_capacity.py"
    cp ${../tools/monitor_collect.py} "$out/tools/monitor_collect.py"
    cp ${../tools/monitor_deliver.py} "$out/tools/monitor_deliver.py"
    cp ${../tools/monitor_heartbeat.py} "$out/tools/monitor_heartbeat.py"
    cp ${../tools/monitor_heartbeat_transport.py} "$out/tools/monitor_heartbeat_transport.py"
    cp ${../tools/monitor_incidents.py} "$out/tools/monitor_incidents.py"
    cp ${../tools/monitor_observer.py} "$out/tools/monitor_observer.py"
    cp ${../tools/monitor_publish.py} "$out/tools/monitor_publish.py"
    cp ${../tools/monitor_receive.py} "$out/tools/monitor_receive.py"
    cp ${../tools/monitor_schedule.py} "$out/tools/monitor_schedule.py"
    cp ${./monitor-heartbeat-fixture.py} "$out/tools/fixture.py"
  '';
  policy = "${tools}/tools/monitor-heartbeat-openssl.cnf";
  python = "${pkgs.python3}/bin/python3";
  transport = "${python} -B ${tools}/tools/monitor_heartbeat_transport.py";
  node = {...}: {
    virtualisation = {
      memorySize = 512;
      cores = 1;
    };
    environment.systemPackages = [pkgs.openssl];
  };
in
  pkgs.testers.runNixOSTest {
    name = "terrace-monitor-heartbeat";
    nodes = {
      checker = node;
      observer = {
        imports = [node];
        networking.firewall.allowedTCPPorts = [9443 9444];
      };
    };
    testScript = ''
      import json, shlex

      run_id = "a" * 32
      fixture = "/root/heartbeat-proof"
      endpoint = "https://observer:9443/v1/heartbeat"
      pair = f"monitor='edge-fixture', pair_run='{run_id}'"
      transport = "${transport}"

      def copy_public(source, destination, name):
          data = source.succeed(f"base64 -w0 {fixture}/{name}").strip()
          destination.succeed(f"printf %s {shlex.quote(data)} | base64 -d > {fixture}/{name}")

      helper = "${python} -B ${tools}/tools/fixture.py"

      def cycle(sequence):
          checker.succeed(
              f"cd {fixture} && timeout 25 ${python} -B ${tools}/tools/monitor_schedule.py "
              f"--monitor edge-fixture --scope independent --probe-only --once --expires-at {end} "
              f"--state {fixture}/probe.json --probes checks.json --ca-file ca.pem "
              f"--delivery delivery.json --heartbeat-config {fixture}/publish.json"
          )
          receipt = json.loads(observer.succeed(f"cat {fixture}/heartbeat.json"))
          assert receipt["sequence"] == sequence

      def observe_state(expected, count):
          receipt = observer.succeed(
              f"cd {fixture} && timeout 8 ${python} -B ${tools}/tools/monitor_observer.py "
              f"--monitor edge-fixture --pair-run {run_id} --not-before {start} --expires-at {end} "
              f"--max-age 15 --incidents-state {fixture}/incidents.json --heartbeat-state {fixture}/heartbeat.json"
          )
          assert json.loads(receipt) == {"status": expected, "events": count}

      def deliver_watch(count):
          result = observer.succeed(
              f"cd {fixture} && timeout 20 ${python} -B ${tools}/tools/monitor_deliver.py "
              f"--monitor edge-fixture --state {fixture}/incidents.json --source watch --config delivery.json"
          )
          assert json.loads(result)["delivered"] == count

      def observe(expected, count):
          observe_state(expected, count)
          deliver_watch(count)

      def freshness(expected, age):
          expression = (
              "import sys,time; sys.path.insert(0, '${tools}/tools'); "
              "from monitor_heartbeat import evaluate_heartbeat; "
              f"result=evaluate_heartbeat('{fixture}/heartbeat.json', {pair}, not_before={start}, "
              f"expires_at={end}, now=int(time.time()), max_age={age}); "
              f"assert result == {{'status': '{expected}'}}, result"
          )
          return f"${python} -B -c {shlex.quote(expression)}"

      start_all()
      try:
          for machine, name in ((checker, "checker"), (observer, "observer")):
              machine.wait_for_unit("multi-user.target")
              machine.succeed(f"install -d -m 0700 {fixture}")
              machine.succeed(
                  f"cd {fixture}; umask 077; timeout 10 openssl req -new -newkey rsa:2048 -nodes "
                  f"-subj /CN={name} -keyout {name}.key -out {name}.csr >/dev/null 2>&1"
              )
          copy_public(checker, observer, "checker.csr")
          observer.succeed(rf"""set -e
              cd {fixture}
              umask 077
              timeout 10 openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj /CN=fixture-ca \
                -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign \
                -keyout ca.key -out ca.pem >/dev/null 2>&1
              for role in observer checker; do
                printf '%s\n' basicConstraints=critical,CA:FALSE keyUsage=critical,digitalSignature \
                  subjectKeyIdentifier=hash authorityKeyIdentifier=keyid,issuer > "$role.ext"
                if test "$role" = observer; then
                  printf '%s\n' extendedKeyUsage=serverAuth subjectAltName=DNS:observer >> "$role.ext"
                else
                  printf '%s\n' extendedKeyUsage=clientAuth >> "$role.ext"
                fi
                timeout 10 openssl x509 -req -in "$role.csr" -CA ca.pem -CAkey ca.key -CAcreateserial \
                  -days 30 -extfile "$role.ext" -out "$role.pem" >/dev/null 2>&1 || exit 1
              done
          """)
          copy_public(observer, checker, "ca.pem")
          copy_public(observer, checker, "checker.pem")

          for machine in (observer, checker):
              machine.succeed(f"chmod 0600 {fixture}/*.pem {fixture}/*.key")
          observer.succeed(
              "systemd-run --unit=heartbeat-fixture --property=RuntimeMaxSec=260 "
              f"{helper} serve"
          )
          observer.wait_until_succeeds("ss -Hltn 'sport = :9444' | grep .", timeout=12)
          observer.succeed(
              f"cd {fixture} && openssl pkeyutl -encrypt -certin -inkey checker.pem "
              "-pkeyopt rsa_padding_mode:oaep -pkeyopt rsa_oaep_md:sha256 -in probe-bearer -out sealed"
          )
          copy_public(observer, checker, "sealed")
          checker.succeed(
              f"cd {fixture} && umask 077 && openssl pkeyutl -decrypt -inkey checker.key "
              "-pkeyopt rsa_padding_mode:oaep -pkeyopt rsa_oaep_md:sha256 -in sealed -out probe-bearer"
          )
          start = int(observer.succeed("date +%s")) - 5
          end = start + 240
          observer.succeed(
              "systemd-run --unit=heartbeat-proof --property=RuntimeMaxSec=250 "
              "--setenv=OPENSSL_CONF=${policy} "
              f"{transport} receive --bind 0.0.0.0 --port 9443 --ca {fixture}/ca.pem "
              f"--cert {fixture}/observer.pem --key {fixture}/observer.key "
              f"--state {fixture}/heartbeat.json --monitor edge-fixture --pair-run {run_id} "
              f"--not-before {start} --expires-at {end}"
          )

          def wait_receiver():
              observer.wait_until_succeeds("ss -Hltn 'sport = :9443' | grep .", timeout=12)

          def restart_receiver():
              pid = "systemctl show heartbeat-proof -p MainPID --value"
              previous = int(observer.succeed(pid))
              assert previous > 0
              observer.succeed("systemctl restart heartbeat-proof", timeout=12)
              wait_receiver()
              assert int(observer.succeed(pid)) not in (0, previous)

          wait_receiver()
          checker.succeed(rf"""set -e
              cd {fixture}
              probe() {{
                timeout 8 openssl s_client -connect observer:9443 -servername observer -verify_hostname observer \
                  -verify_return_error -CAfile ca.pem -cert checker.pem -key checker.key \
                  -brief "$@" </dev/null
              }}
              OPENSSL_CONF=${policy} probe >tls.log 2>&1
              grep -F 'Verification: OK' tls.log
              grep -E '^Negotiated TLS1\.3 group: X25519MLKEM768$' tls.log
              if probe -tls1_3 -groups X25519 >classical.log 2>&1; then exit 1; fi
              grep -Fi 'alert handshake failure' classical.log
              if probe -tls1_2 >legacy.log 2>&1; then exit 1; fi
              grep -Fi 'alert protocol version' legacy.log
          """)
          checker.succeed(f"{helper} checker {start} {end} {run_id}")
          cycle(1)
          observe("fresh", 0)
          observer.succeed(f"touch {fixture}/outage")
          cycle(2)
          cycle(3)
          observe("fresh", 0)
          observer.succeed(f"rm {fixture}/outage")
          cycle(4)
          observe("fresh", 0)

          # The receiver must reopen durable state and reject a replay after restart.
          accepted = json.loads(observer.succeed(f"cat {fixture}/heartbeat.json"))
          assert accepted == json.loads(checker.succeed(f"cat {fixture}/sequence.json"))
          restart_receiver()
          replay = checker.succeed(
              f"cd {fixture} && OPENSSL_CONF=${policy} timeout 8 ${pkgs.curl}/bin/curl "
              f"--silent --show-error --max-time 6 --cacert ca.pem --cert checker.pem --key checker.key "
              f"--json @sequence.json --write-out '\\n%{{http_code}}' {endpoint}", timeout=10
          )
          body, status = replay.strip().splitlines()
          assert status == "400" and json.loads(body) == {"accepted": False}
          assert accepted == json.loads(observer.succeed(f"cat {fixture}/heartbeat.json"))
          observer.succeed(freshness("fresh", 15))
          observe("fresh", 0)

          checker.shutdown()
          observer.wait_until_succeeds(freshness("stale", 15), timeout=35)
          observer.succeed("systemctl is-active heartbeat-proof")
          observe_state("stale", 1)
          # Keep the watch event queued while the heartbeat receiver restarts.
          restart_receiver()
          deliver_watch(1)
          observe("stale", 0)
          checker.start()
          checker.wait_for_unit("multi-user.target")
          # These isolated guests have no NTP source. A fresh RTC after reboot
          # can run ahead of the observer, which must reject future reports.
          checker.wait_until_succeeds(
              f"cd {fixture} && ${pkgs.curl}/bin/curl --fail --silent --max-time 3 "
              "--cacert ca.pem https://observer:9444/ready >/dev/null", timeout=12
          )
          observed = int(observer.succeed("date +%s"))
          assert start < observed < end
          checker.succeed(f"date -u --set=@{observed} >/dev/null")
          cycle(5)
          observe("fresh", 1)
          observe("fresh", 0)
          observer.succeed(f"{helper} verify")
          print("Scheduled HTTPS, stale checker, durable opening and recovery passed.")
          observer.succeed("systemctl stop heartbeat-proof")
          # Same trusted server certificate, but only a classical key share.
          observer.succeed(
              "systemd-run --unit=classical-observer --property=RuntimeMaxSec=25 "
              f"--working-directory={fixture} --property=StandardError=file:{fixture}/classical.log "
              "${pkgs.openssl}/bin/openssl s_server -accept 9443 -tls1_3 -groups X25519 "
              "-cert observer.pem -key observer.key -CAfile ca.pem -Verify 1 -verify_return_error "
              "-quiet -naccept 1"
          )
          observer.wait_until_succeeds("ss -Hltn 'sport = :9443' | grep .", timeout=10)
          checker.fail(
              f"cd {fixture} && OPENSSL_CONF=${policy} timeout 8 {transport} send --url {endpoint} "
              "--ca ca.pem --cert checker.pem --key checker.key --payload sequence.json"
          )
          observer.wait_until_succeeds(
              f"grep -Fi 'no suitable key share' {fixture}/classical.log", timeout=8
          )
          observer.wait_until_succeeds("listeners=$(ss -Hltn 'sport = :9443') && test -z \"$listeners\"", timeout=8)
      finally:
          # A completed transient unit can disappear. Stop the remaining units independently.
          for unit in ("classical-observer", "heartbeat-proof", "heartbeat-fixture"):
              observer.execute(f"systemctl stop {unit}")
          for port in (9443, 9444):
              observer.succeed(f"""listeners=$(ss -Hltn 'sport = :{port}') && test -z "$listeners" """)
          observer.succeed(f"rm -rf {fixture}")
          checker.start()
          checker.succeed(f"rm -rf {fixture}")
    '';
  }
