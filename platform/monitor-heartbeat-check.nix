let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  tools = pkgs.runCommand "monitor-heartbeat-tools" {} ''
    mkdir -p "$out"
    cp ${../tools/https_probe.py} "$out/https_probe.py"
    cp ${../tools/monitor_heartbeat.py} "$out/monitor_heartbeat.py"
    cp ${../tools/monitor_heartbeat_transport.py} "$out/monitor_heartbeat_transport.py"
  '';
  python = "${pkgs.python3}/bin/python3";
  transport = "${python} -B ${tools}/monitor_heartbeat_transport.py";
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
        networking.firewall.allowedTCPPorts = [9443];
      };
    };
    testScript = ''
      import shlex

      run_id = "a" * 32
      fixture = "/root/heartbeat-proof"
      endpoint = "https://observer:9443/v1/heartbeat"
      pair = f"monitor='fixture', pair_run='{run_id}'"
      transport = "${transport}"

      def copy_public(source, destination, name):
          data = source.succeed(f"base64 -w0 {fixture}/{name}").strip()
          destination.succeed(f"printf %s {shlex.quote(data)} | base64 -d > {fixture}/{name}")

      def send(sequence):
          checker.succeed(
              f"cd {fixture}; "
              f"""printf '{{"schema":1,"monitor":"fixture","pair_run":"{run_id}","sequence":{sequence},"observed_at":%s}}' """
              ' "$(date +%s)" > payload.json; '
              f"timeout 8 {transport} send --url {endpoint} --ca ca.pem --cert checker.pem "
              f"--key checker.key --payload payload.json | grep -Fx '{{\"accepted\": true, \"sequence\": {sequence}}}'"
          )

      def freshness(expected, age):
          expression = (
              "import sys,time; sys.path.insert(0, '${tools}'); "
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
              timeout 10 openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=fixture-ca \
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
                  -days 1 -extfile "$role.ext" -out "$role.pem" >/dev/null 2>&1 || exit 1
              done
          """)
          copy_public(observer, checker, "ca.pem")
          copy_public(observer, checker, "checker.pem")

          start = int(observer.succeed("date +%s")) - 5
          end = start + 100
          observer.succeed(
              "systemd-run --unit=heartbeat-proof --property=RuntimeMaxSec=110 "
              f"{transport} receive --bind 0.0.0.0 --port 9443 --ca {fixture}/ca.pem "
              f"--cert {fixture}/observer.pem --key {fixture}/observer.key "
              f"--state {fixture}/heartbeat.json --monitor fixture --pair-run {run_id} "
              f"--not-before {start} --expires-at {end}"
          )
          observer.wait_until_succeeds("ss -Hltn 'sport = :9443' | grep .", timeout=12)
          checker.succeed(rf"""set -e
              cd {fixture}
              timeout 8 openssl s_client -connect observer:9443 -servername observer -verify_hostname observer \
                -verify_return_error -CAfile ca.pem -cert checker.pem -key checker.key \
                -tls1_3 -groups X25519MLKEM768 -brief </dev/null >tls.log 2>&1
              grep -F 'Verification: OK' tls.log
              grep -E '^Negotiated TLS1\.3 group: X25519MLKEM768$' tls.log
          """)
          send(1)
          observer.succeed(freshness("fresh", 5))

          checker.shutdown()
          observer.wait_until_succeeds(freshness("stale", 5), timeout=15)
          observer.succeed("systemctl is-active heartbeat-proof")
          checker.start()
          checker.wait_for_unit("multi-user.target")
          send(2)
          observer.succeed(freshness("fresh", 5))
      finally:
          observer.succeed("systemctl stop heartbeat-proof")
          observer.fail("ss -Hltn 'sport = :9443' | grep .")
          observer.succeed(f"rm -rf {fixture}")
          checker.start()
          checker.succeed(f"rm -rf {fixture}")
    '';
  }
