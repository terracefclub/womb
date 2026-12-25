# Issue, renewal and expiry alert of a website-environments host (website-environments-certificates.nix)
# against a local ACME server. Renewal and expiry happen by moving the guests' clocks. Synthetic data only.
{
  pkgs,
  release,
}: let
  inherit (pkgs) lib;
  # Not the placeholder, for which ACME is refused.
  sandboxDomain = "terrace-sandboxes.test";
  hostnames = import ./website-hostnames.nix {
    domain = "terracefclub.org";
    inherit sandboxDomain;
  };
  staging = hostnames.environment "staging";
  sandbox = hostnames.sandbox 7;
  system = import ./website-sandbox-system.nix {
    inherit pkgs release sandboxDomain;
    inherit (release) contract;
    pullRequest = 7;
    privateCA = true;
  };
  # HTTPS of the local ACME server and of the synthetic alert sink. Pebble makes its issuing roots at start.
  servers = pkgs.runCommand "terrace-certificates-test-servers" {nativeBuildInputs = [pkgs.openssl];} ''
    mkdir $out && cd $out
    openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes -keyout ca.key -out ca.pem -subj '/CN=Terrace certificates test CA' -addext keyUsage=critical,keyCertSign 2>/dev/null
    for name in acme receiver; do
      openssl req -newkey rsa:2048 -sha256 -nodes -keyout $name.key -out request.pem -subj /CN=$name 2>/dev/null
      printf 'basicConstraints=critical,CA:FALSE\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:%s\n' $name >extensions
      openssl x509 -req -sha256 -days 3650 -in request.pem -CA ca.pem -CAkey ca.key -CAcreateserial -extfile extensions -out $name.pem 2>/dev/null
    done
  '';
  pebble = pkgs.writeText "pebble.json" (builtins.toJSON {
    pebble = {
      listenAddress = "0.0.0.0:14000";
      managementListenAddress = "0.0.0.0:15000";
      certificate = "${servers}/acme.pem";
      privateKey = "${servers}/acme.key";
      httpPort = 80;
      tlsPort = 443;
      ocspResponderURL = "";
      externalAccountBindingRequired = false;
      certificateValidityPeriod = 90 * 86400;
    };
  });
  # Stands in for a DNS provider's API: lego calls it with present|cleanup, record and value.
  dns = pkgs.writeShellScript "test-dns-provider" ''
    case $1 in
      present) exec ${pkgs.curl}/bin/curl -fsS -d "{\"host\":\"$2\",\"value\":\"$3\"}" http://acme:8055/set-txt ;;
      *) exec ${pkgs.curl}/bin/curl -fsS -d "{\"host\":\"$2\"}" http://acme:8055/clear-txt ;;
    esac
  '';
  receiver = pkgs.runCommand "monitor-receiver" {} ''
    mkdir -p "$out"
    cp ${../tools/https_probe.py} "$out/https_probe.py"
    cp ${../tools/monitor_capacity.py} "$out/monitor_capacity.py"
    cp ${../tools/monitor_incidents.py} "$out/monitor_incidents.py"
    cp ${../tools/monitor_receive.py} "$out/monitor_receive.py"
    cp ${./monitor-fixture.py} "$out/fixture.py"
  '';
in {
  name = "terrace-website-certificates";
  nodes = {
    acme = {nodes, ...}: {
      networking.firewall.enable = false;
      environment.systemPackages = [pkgs.iptables];
      systemd.services = {
        pebble = {
          wantedBy = ["multi-user.target"];
          after = ["challtestsrv.service"];
          environment = {
            PEBBLE_VA_NOSLEEP = "1";
            PEBBLE_WFE_NONCEREJECT = "0";
            PEBBLE_AUTHZREUSE = "0";
          };
          serviceConfig.ExecStart = "${pkgs.pebble}/bin/pebble -config ${pebble} -dnsserver 127.0.0.1:8053";
        };
        # Answers the server's lookups: every name is the environments host.
        challtestsrv = {
          wantedBy = ["multi-user.target"];
          serviceConfig.ExecStart = "${pkgs.pebble}/bin/pebble-challtestsrv -defaultIPv4 ${nodes.host.networking.primaryIPAddress} -defaultIPv6 '' -http01 '' -https01 '' -tlsalpn01 '' -doh '' -dnsserver :8053 -management :8055";
        };
      };
    };
    host = {...}: {
      imports = [./website-environments.nix];
      virtualisation = {
        memorySize = 10240;
        cores = 4;
        diskSize = 12288;
        additionalPaths = [system];
      };
      environment.systemPackages = [pkgs.openssl pkgs.sqlite pkgs.jq];
      terrace.websiteEnvironments = {
        enable = true;
        instances.staging = {
          kind = "staging";
          index = 2;
          inherit release;
          privateCA = true;
        };
        sandboxes.enable = true;
        inherit sandboxDomain;
        certificates = {
          automatic = true;
          directory = "https://acme:14000/dir";
          acceptTerms = true;
          contact = "tls@terrace.test";
          dnsProvider = "exec";
          dnsEnvironmentFile = "/run/test-inputs/dns.env";
          retrySeconds = 20;
        };
      };
      # The local DNS stand-in has no zones to compare with.
      security.acme.certs.sandbox = {
        dnsAuthoritativePropagationCheck = false;
        dnsRecursivePropagationCheck = false;
        dnsResolver = "acme:8053";
      };
      systemd.services =
        lib.genAttrs ["acme-order-renew-staging" "acme-order-renew-sandbox"] (_: {
          environment.LEGO_CA_CERTIFICATES = "${servers}/ca.pem";
          requires = ["test-inputs.service"];
          after = ["test-inputs.service"];
        })
        // {
          # What the operator of a real host provides: the DNS token file, and here the local authority's roots.
          test-inputs = {
            requiredBy = ["container@staging.service"];
            before = ["container@staging.service" "terrace-monitor.service"];
            after = ["systemd-tmpfiles-setup.service" "network-online.target"];
            wants = ["network-online.target"];
            path = [pkgs.curl pkgs.openssl];
            serviceConfig = {
              Type = "oneshot";
              RemainAfterExit = true;
              UMask = "0077";
              RuntimeDirectory = "test-inputs";
            };
            script = ''
              printf 'EXEC_PATH=${dns}\nLEGO_DISABLE_CNAME_SUPPORT=true\n' >/run/test-inputs/dns.env
              curl -fsS --retry 60 --retry-delay 1 --retry-all-errors --cacert ${servers}/ca.pem https://acme:15000/roots/0 >/run/test-inputs/roots.pem
              for directory in staging/tls sandbox-tls; do
                install -m 0400 /run/test-inputs/roots.pem /var/lib/terrace-environments/$directory/ca.pem
              done
              mkdir -p /var/lib/monitor-fixture && cd /var/lib/monitor-fixture
              install -m 0600 ${servers}/receiver.pem server.pem
              install -m 0600 ${servers}/receiver.key server.key
              install -m 0600 ${servers}/ca.pem ca.pem
              openssl rand -hex 32 >bearer
              printf '%s' '{"schema":1,"host":"receiver","address":"127.0.0.1","port":9444,"caFile":"/var/lib/monitor-fixture/ca.pem","bearerFile":"/var/lib/monitor-fixture/bearer"}' >delivery.json
            '';
          };
          # The synthetic sink; nothing leaves this machine.
          monitor-receiver = {
            wantedBy = ["multi-user.target"];
            after = ["test-inputs.service"];
            requires = ["test-inputs.service"];
            serviceConfig.ExecStart = "${pkgs.python3}/bin/python3 -B ${receiver}/fixture.py";
            environment.PYTHONPATH = "${receiver}";
          };
        };
      # Off on a real host until the owner chooses a destination.
      specialisation.monitored.configuration.terrace.monitor = {
        enable = true;
        name = "app";
        interval = "3s";
        deliveryConfig = "/var/lib/monitor-fixture/delivery.json";
      };
    };
    client = {nodes, ...}: {
      networking.hosts.${nodes.host.networking.primaryIPAddress} = lib.attrValues staging ++ lib.attrValues sandbox;
      environment.systemPackages = [pkgs.curl pkgs.openssl];
    };
  };
  testScript = ''
    import json, time

    STAGING = json.loads(${builtins.toJSON (builtins.toJSON staging)})
    SANDBOX = json.loads(${builtins.toJSON (builtins.toJSON sandbox)})
    BASE = "/var/lib/monitor-fixture"
    clock = {"offset": 0.0}

    def set_clocks(days=0):
        """All guests together: the authority issues from its own clock."""
        clock["offset"] += days * 86400
        for machine in [acme, client, host]:
            machine.succeed(f"date -u -s @{time.time() + clock['offset']:.3f} >/dev/null")

    def served(name):
        return client.succeed(f"echo | openssl s_client -connect {name}:443 -servername {name} -verify_return_error -verify_hostname {name} -CAfile /root/roots.pem 2>/dev/null | openssl x509 -noout -fingerprint -sha256").strip()

    def nginx(name):
        return host.succeed(f"nixos-container run {name} -- /run/current-system/sw/bin/systemctl show nginx.service -p MainPID --value").strip()

    def order(name):
        return f"acme-order-renew-{name}.service"

    def events():
        raw = host.succeed(f'test ! -e {BASE}/events.sqlite || sqlite3 -readonly {BASE}/events.sqlite "select payload from accepted_events" 2>/dev/null || true')
        return [(e["phase"], e["subject"]) for e in map(json.loads, raw.splitlines())]

    start_all()
    acme.wait_for_unit("pebble.service")
    host.wait_for_unit("multi-user.target", timeout=900)
    set_clocks()

    with subtest("first start on a placeholder, then issue by http-01 and dns-01"):
        host.wait_for_unit("container@staging.service", timeout=900)
        for name in ["staging", "sandbox"]:
            host.wait_until_succeeds(f"test -e /var/lib/acme/{name}/acme-success && test $(systemctl show {order(name)} -p ActiveState --value) = inactive", timeout=300)
        client.succeed("cat >/root/roots.pem <<'PEM'\n" + host.succeed("cat /run/test-inputs/roots.pem") + "\nPEM")
        print(host.succeed("terrace-environment release staging 2>&1", timeout=900))
        assert "HTTP-01" in host.succeed(f"journalctl -u {order('staging')} -o cat --no-pager")
        assert "DNS-01" in host.succeed(f"journalctl -u {order('sandbox')} -o cat --no-pager")
        host.succeed("terrace-sandbox create 7 ${system}", timeout=1200)
        first = {"staging": served(STAGING["web"]), "pr-7": served(SANDBOX["web"])}
        assert len(set(served(name) for name in STAGING.values())) == 1
        print(host.succeed("terrace-certificates check"))
        # Port 80 carries only the challenge and a redirect.
        address = client.succeed(f"getent hosts {STAGING['web']} | cut -d' ' -f1").strip()
        assert client.succeed(f"curl -s -o /dev/null -w '%{{http_code}} %{{redirect_url}}' http://{STAGING['web']}/x").strip() == f"301 https://{STAGING['web']}/x"
        assert client.succeed(f"curl -s -o /dev/null -w '%{{http_code}}' http://{address}/").strip() == "421"

    with subtest("a renewal that is not due changes nothing"):
        host.succeed("terrace-certificates renew staging")
        assert served(STAGING["web"]) == first["staging"]

    with subtest("the timer renews with a third of the lifetime left, without a restart"):
        before = {name: nginx(name) for name in ["staging", "pr-7"]}
        set_clocks(days=65)
        for name, public in [("staging", STAGING["web"]), ("pr-7", SANDBOX["web"])]:
            with host.nested(f"await renewal of {name}"):
                retry(lambda _, public=public, name=name: served(public) != first[name], timeout_seconds=300)
        assert {name: nginx(name) for name in before} == before, "nginx was restarted"
        assert client.succeed(f"curl --cacert /root/roots.pem -s -o /dev/null -w '%{{http_code}}' https://{STAGING['web']}/").strip() == "200"
        print(host.succeed("terrace-certificates check"))
        for file in ["staging/tls", "sandbox-tls"]:
            assert host.succeed(f"stat -c '%a %U' /var/lib/terrace-environments/{file}/key.pem").strip() == "400 root"

    with subtest("a certificate that cannot be renewed raises an alert at the synthetic sink"):
        host.fail("systemctl cat terrace-monitor.timer")
        host.succeed("/run/booted-system/specialisation/monitored/bin/switch-to-configuration test", timeout=600)
        host.wait_until_succeeds("test -s /var/lib/terrace-monitor/check.state", timeout=60)
        assert host.succeed("systemctl list-units --failed --plain --no-legend").strip() == ""
        assert events() == [], events()
        acme.succeed("iptables -I INPUT -p tcp --dport 14000 -j REJECT")
        set_clocks(days=78)
        host.wait_until_succeeds("systemctl is-failed terrace-certificates-check.service", timeout=300)
        report = host.succeed("journalctl -u terrace-certificates-check.service -o cat --no-pager -n 20")
        assert "fewer than 14 days left" in report and "sandbox wildcard: FAIL" in report, report
        with host.nested("await the alert"):
            retry(lambda _: ("opened", "unit/failed-units") in events(), timeout_seconds=120)

    with subtest("the operator's renew recovers and clears the alert"):
        acme.succeed("iptables -D INPUT -p tcp --dport 14000 -j REJECT")
        for name in ["staging", "sandbox"]:
            host.succeed(f"terrace-certificates renew {name}", timeout=300)
        print(host.succeed("terrace-certificates check"))
        with host.nested("await the recovery"):
            retry(lambda _: events()[-1:] == [("recovered", "unit/failed-units")], timeout_seconds=120)
        host.succeed("systemctl stop container@staging.service && terrace-sandbox destroy 7", timeout=300)
  '';
}
