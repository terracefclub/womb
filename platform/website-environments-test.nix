# Production, staging and pull-request sandboxes side by side on one host, on their real names
# (docs/website-environments.md). Synthetic data and a disposable CA only.
{
  pkgs,
  release,
  previous,
}: let
  inherit (pkgs) lib;
  domain = "terracefclub.org";
  # Its own registrable domain, as on a real host.
  sandboxDomain = "terrace-sandboxes.example";
  hostnames = import ./website-hostnames.nix {inherit domain sandboxDomain;};
  environments = {
    prod = hostnames.environment "prod";
    staging = hostnames.environment "staging";
  };
  sandboxNames = lib.genAttrs ["7" "8" "9"] (number: hostnames.sandbox (lib.toInt number));
  allNames = lib.concatMap lib.attrValues (lib.attrValues (environments // sandboxNames));
  sandbox = pullRequest: build:
    import ./website-sandbox-system.nix {
      inherit pkgs domain pullRequest;
      inherit (build) contract;
      release = build;
      privateCA = true;
    };
  systems = {
    "7" = sandbox 7 previous;
    "7-updated" = sandbox 7 release;
    "8" = sandbox 8 release;
    "9" = sandbox 9 release;
  };
  sshKeys = import "${pkgs.path}/nixos/tests/ssh-keys.nix" pkgs;
  # One disposable CA, one certificate and key per environment. Referenced by path only (test-trust.nix).
  tls = pkgs.runCommand "terrace-environments-test-tls" {nativeBuildInputs = [pkgs.openssl];} ''
    mkdir $out && cd $out
    openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes -keyout ca.key -out ca.pem -subj '/CN=Terrace environments test CA' -addext keyUsage=critical,keyCertSign,cRLSign 2>/dev/null
    ${lib.concatStrings (lib.mapAttrsToList (name: hosts: ''
        mkdir ${name}
        openssl req -newkey rsa:2048 -sha256 -nodes -keyout ${name}/key.pem -out ${name}/csr.pem -subj '/CN=${hosts.web}' 2>/dev/null
        printf 'basicConstraints=critical,CA:FALSE\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\nsubjectAltName=${lib.concatMapStringsSep "," (host: "DNS:${host}") (lib.attrValues hosts)}\n' >${name}/extensions
        openssl x509 -req -sha256 -days 3650 -in ${name}/csr.pem -CA ca.pem -CAkey ca.key -CAcreateserial -extfile ${name}/extensions -out ${name}/cert.pem 2>/dev/null
        cp ca.pem ${name}/ca.pem
      '')
      (environments // {sandboxes = {web = "*.${sandboxDomain}";};}))}
  '';
  # tools/website-promote itself moves production's pin, in a disposable repository, and each
  # production system below is built from the files it leaves. The real pins are not touched.
  pins = pkgs.runCommand "terrace-website-promotion" {nativeBuildInputs = [pkgs.python3 pkgs.gitMinimal];} ''
    export HOME=$TMPDIR
    mkdir -p $out womb/tools womb/platform && cd womb
    cp ${../tools/website-promote} tools/website-promote
    git init -q -b trunk . && git config user.name test && git config user.email test@terrace.invalid
    record() {
      git add -A && git commit -q -m "$1"
      mkdir $out/$1 && cp platform/website-release.json platform/website-release-prod.json $out/$1/
    }
    cp --no-preserve=mode ${./website-release.json} platform/website-release.json
    cp --no-preserve=mode ${./production/deploy-previous-release.json} platform/website-release-prod.json
    record staged
    python3 -B tools/website-promote prod
    cmp platform/website-release.json platform/website-release-prod.json
    record promoted
    python3 -B tools/website-promote rollback ${builtins.substring 0 12 previous.revision}
    record rolledback
    cmp $out/staged/website-release-prod.json $out/rolledback/website-release-prod.json
  '';
  known = [
    {
      pin = lib.importJSON ./website-release.json;
      value = release;
    }
    {
      pin = lib.importJSON ./production/deploy-previous-release.json;
      value = previous;
    }
  ];
  find = what: matches: (lib.findFirst matches (throw "The pin names an unknown ${what}.") known).value;
  releases = lib.genAttrs ["staged" "promoted" "rolledback"] (step:
    import ./website-pinned-releases.nix {
      inherit pkgs;
      pins = "${pins}/${step}";
      archives = "/unused";
      # The pin alone selects the build; both were verified against their pins by the caller.
      build = {pin, ...}: find "release" (item: item.pin.revision == pin.revision);
      # The producer is chosen by the pin's own hashes, never by the release beside it.
      contract = {pins, ...}: (find "realm producer" (item: item.pin.identity == pins)).contract;
    });
  # Test-only accounts for the production instance, written after its normal `init`.
  accounts = pkgs.writeText "accounts.ts" ''
    import { randomBytes } from 'node:crypto'
    import { writeFileSync } from 'node:fs'
    import { syntheticIdentityRoles } from '${release.contract}/identity/tools/realm-config.ts'
    const secret = () => randomBytes(32).toString('hex')
    const adminPassword = secret()
    const write = (name: string, value: string) => writeFileSync('/var/lib/terrace-environments/prod/inputs/' + name, value, { mode: 0o400, flag: 'wx' })
    write('credentials.json', JSON.stringify({ adminPassword, users: syntheticIdentityRoles.map(user => ({ ...user, password: secret() })) }))
    write('keycloak.env', `KC_BOOTSTRAP_ADMIN_USERNAME=gateway-fixture-bootstrap\nKC_BOOTSTRAP_ADMIN_PASSWORD=''${adminPassword}\n`)
  '';
in
  assert lib.assertMsg (releases.staged.prod.contract != releases.staged.staging.contract && releases.promoted.prod.contract == releases.staged.staging.contract && releases.rolledback.prod.contract == releases.staged.prod.contract) "production's realm producer must move with its own pin only"; {
    name = "terrace-website-environments";
    nodes = {
      host = {
        lib,
        nodes,
        ...
      }: {
        imports = [./website-environments.nix];
        virtualisation = {
          memorySize = 14336;
          cores = 6;
          diskSize = 16384;
          additionalPaths = lib.attrValues systems;
        };
        terrace.websiteEnvironments = {
          enable = true;
          inherit domain;
          egressInterface = "eth1";
          sandboxes = {
            enable = true;
            max = 2;
            # The refusal without this is checked below; a real host never sets it.
            allowBesideProduction = true;
          };
          instances = lib.mapAttrs (name: values:
            values
            // {
              privateCA = true;
              backup = {
                repository = "sftp:${name}@${nodes.client.networking.primaryIPAddress}:restic";
                knownHosts = "${nodes.client.networking.primaryIPAddress} ${sshKeys.snakeOilEd25519PublicKey}";
              };
            }) {
            prod = {
              kind = "production";
              index = 1;
              release = releases.staged.prod;
              extraConfig.terrace.websiteEnvironment.syntheticForTest = true;
            };
            staging = {
              kind = "staging";
              index = 2;
              release = releases.staged.staging;
            };
          };
        };
        # The host as deployed after each reviewed pin change.
        specialisation = lib.genAttrs ["promoted" "rolledback"] (step: {
          configuration.terrace.websiteEnvironments.instances.prod.release = lib.mkForce releases.${step}.prod;
        });
        systemd.services.environment-test-inputs = {
          requiredBy = ["container@prod.service" "container@staging.service"];
          before = ["container@prod.service" "container@staging.service" "terrace-environments-distinct.service"];
          after = ["systemd-tmpfiles-setup.service"];
          path = [pkgs.coreutils pkgs.openssh pkgs.openssl];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
            UMask = "0077";
          };
          script = ''
            for name in prod staging; do
              directory=/var/lib/terrace-environments/$name
              install -m 0400 ${tls}/$name/*.pem $directory/tls/
              openssl rand -hex 32 >$directory/backup/password
              ssh-keygen -q -t ed25519 -N "" -C "" -f $directory/backup/ssh-key
              chmod 0400 $directory/backup/*
            done
            install -m 0400 ${tls}/sandboxes/*.pem /var/lib/terrace-environments/sandbox-tls/
            /run/current-system/sw/bin/terrace-environment init prod
            ${pkgs.bun}/bin/bun ${accounts}
          '';
        };
        environment.systemPackages = [pkgs.jq pkgs.netcat-openbsd pkgs.openssh];
      };
      client = {nodes, ...}: {
        virtualisation.memorySize = 3072;
        # `sibling` is where sandboxes would be without their own domain; no environment claims it.
        networking.hosts.${nodes.host.networking.primaryIPAddress} = allNames ++ [domain "www.${domain}" "sibling.${domain}"];
        environment.variables.TERRACE_BROWSER_BINARY = "${pkgs.chromium}/bin/chromium";
        environment.etc."cookie-isolation.py".source = ./website-environment/cookie_isolation.py;
        environment.etc."terrace-test-ca.pem".source = "${tls}/ca.pem";
        documentation.doc.enable = false;
        environment.systemPackages = [pkgs.curl pkgs.jq pkgs.restic pkgs.netcat-openbsd (pkgs.python3.withPackages (ps: [ps.playwright]))];
        environment.etc."gateway-protocol.py".source = ./website-gateway/protocol.py;
        # The off-site storage provider: one account per environment.
        services.openssh = {
          enable = true;
          hostKeys = [];
          extraConfig = "HostKey /etc/ssh/test_host_key";
          settings.PasswordAuthentication = false;
        };
        systemd.services.sshd.preStart = "install -m 0400 ${sshKeys.snakeOilEd25519PrivateKey} /etc/ssh/test_host_key";
        users.users = lib.genAttrs ["prod" "staging"] (_: {isNormalUser = true;});
      };
    };
    testScript = {nodes, ...}: ''
      ${import ./test-trust.nix {inherit pkgs;}}
      import json, shlex
      CA = "/etc/terrace-test-ca.pem"
      CURL = "curl --cacert " + CA + " --silent --max-time 20 "
      HOSTS = json.loads(${builtins.toJSON (builtins.toJSON environments)})
      SANDBOXES = {f"pr-{number}": names for number, names in json.loads(${builtins.toJSON (builtins.toJSON sandboxNames)}).items()}
      SYSTEMS = json.loads(${builtins.toJSON (builtins.toJSON (lib.mapAttrs (_: toString) systems))})
      OLD, NEW = "${previous.revision}", "${release.revision}"

      def inside(name, command):
          return host.succeed(f"nixos-container run {name} -- /run/current-system/sw/bin/bash -c {shlex.quote(command)}", timeout=300)

      def release(name, options=""):
          status, output = host.execute(f"terrace-environment release {name} {options} 2>&1", timeout=900)
          if status:
              # Synthetic data only, so the environment's journals may be shown.
              print(host.execute(f"nixos-container run {name} -- journalctl --namespace='*' --no-pager -n 120 2>&1")[1])
          assert status == 0, output
          print(output.strip())

      def protocol(name, action, phase=""):
          return inside(name, f"TERRACE_SYNTHETIC_PHASE={phase} terrace-environment-protocol {action}").strip()

      def code(url, extra=""):
          return client.succeed(CURL + extra + f" -o /dev/null -w '%{{http_code}}' {shlex.quote(url)}").strip()

      def event(name, slug):
          return code(f"https://{ {**HOSTS, **SANDBOXES}[name]['web']}/events/{slug}/")

      def database(name, query, db="terrace_cms"):
          return inside(name, f"runuser -u postgres -- psql -XAt -d {db} -c {shlex.quote(query)}").strip()

      def status():
          return {row["name"]: row for row in map(json.loads, host.succeed("terrace-environment status").splitlines())}

      start_all()
      client.wait_for_unit("sshd.service")
      for name in HOSTS:
          host.wait_for_unit(f"container@{name}.service", timeout=900)
          key = host.succeed(f"ssh-keygen -y -f /var/lib/terrace-environments/{name}/backup/ssh-key").strip()
          client.succeed(f"install -d -m 0700 -o {name} /home/{name}/.ssh && echo {shlex.quote(key)} >/home/{name}/.ssh/authorized_keys && chown {name} /home/{name}/.ssh/authorized_keys")

      with subtest("both environments release side by side on their own names and certificates"):
          # Nothing serves before the explicit release.
          assert code(f"https://{HOSTS['prod']['web']}/") == "502"
          for name in HOSTS:
              release(name)
              trust_consistent(client, CA, HOSTS[name]["web"] + ":443", list(HOSTS[name].values()), name)
              assert code(f"https://{HOSTS[name]['web']}/") == "200"
              headers = client.succeed(CURL + f"-D - -o /dev/null https://{HOSTS[name]['web']}/events/").lower()
              assert f"x-terrace-environment: {name}" in headers, headers
              assert ("x-robots-tag: noindex, nofollow" in headers) == (name == "staging"), headers
              issuer = json.loads(client.succeed(CURL + f"https://{HOSTS[name]['identity']}/realms/terrace/.well-known/openid-configuration"))["issuer"]
              assert issuer == f"https://{HOSTS[name]['identity']}/realms/terrace"
          # Staging already has the newer realm definition; production was built and initialised with its own.
          realm = {name: json.loads(host.succeed(f"cat /var/lib/terrace-environments/{name}/inputs/terrace-realm.json")) for name in HOSTS}
          assert realm["staging"].get("adminEventsEnabled") is True and "adminEventsEnabled" not in realm["prod"]
          rows = status()
          assert rows["prod"]["released"] == OLD and rows["staging"]["released"] == NEW, rows
          # The base domain and www are not claimed: the router closes the connection.
          for name in ["${domain}", "www.${domain}"]:
              client.fail(CURL + f"https://{name}/")
          # A name of one environment is refused inside another one's TLS session.
          assert code(f"https://{HOSTS['staging']['web']}/", f"-H 'Host: {HOSTS['prod']['web']}'") == "421"

      with subtest("identity login, roles and publication in each environment"):
          for name in HOSTS:
              print(name, protocol(name, "test"))

      with subtest("a write in one environment is invisible in the other"):
          protocol("staging", "publish synthetic-only-staging")
          protocol("prod", "publish synthetic-only-prod")
          assert [event("staging", "synthetic-only-staging"), event("prod", "synthetic-only-staging")] == ["200", "404"]
          assert [event("prod", "synthetic-only-prod"), event("staging", "synthetic-only-prod")] == ["200", "404"]
          assert database("staging", "select system_identifier from pg_control_system()") != database("prod", "select system_identifier from pg_control_system()")
          # The website sees the real client address through both proxies, not the router's: each client
          # network (the website counts per /24) gets its own five applications before the limit.
          hosts = shlex.quote(json.dumps([HOSTS["prod"][kind] for kind in ["web", "cms", "identity"]]))
          apply = f"TERRACE_PROTOCOL_HOSTS={hosts} SSL_CERT_FILE={CA} python3 /etc/gateway-protocol.py apply-other"
          addresses = ["${nodes.host.networking.primaryIPAddress}", "${nodes.client.networking.primaryIPAddress}"]
          print(client.succeed(apply, timeout=180).strip())
          client.succeed(f"ip address add 198.18.7.1/32 dev eth1 && ip route add {addresses[0]}/32 dev eth1 src 198.18.7.1")
          host.succeed(f"ip route add 198.18.7.1/32 via {addresses[1]}")
          print(client.succeed(apply, timeout=180).strip())
          client.succeed(f"ip route delete {addresses[0]}/32 && ip address delete 198.18.7.1/32 dev eth1")
          host.succeed("ip route delete 198.18.7.1/32")

      with subtest("staging credentials fail against production"):
          def token(environment, secret_from):
              secret = host.succeed(f"sed -n 's/^MEMBER_AUTH_CLIENT_SECRET=//p' /var/lib/terrace-environments/{secret_from}/inputs/web.env").strip()
              client.succeed(f"umask 077; printf 'client_id=terrace-web&client_secret=%s&grant_type=authorization_code&code=invalid&redirect_uri=https://{HOSTS[environment]['web']}/auth/callback' {secret} >/root/body")
              return json.loads(client.succeed(CURL + f"--data @/root/body https://{HOSTS[environment]['identity']}/realms/terrace/protocol/openid-connect/token"))["error"]
          # Its own client secret gets as far as the bad code; the other environment's is not a client at all.
          assert token("prod", "prod") == "invalid_grant"
          assert token("prod", "staging") == "unauthorized_client", token("prod", "staging")
          assert token("staging", "prod") == "unauthorized_client"
          # A staging account's password does not open production.
          host.succeed("cp -p /var/lib/terrace-environments/prod/inputs/credentials.json /root/prod-credentials.json"
                       " && cp /var/lib/terrace-environments/staging/inputs/credentials.json /var/lib/terrace-environments/prod/inputs/credentials.json")
          host.fail("nixos-container run prod -- terrace-environment-protocol test")
          host.succeed("cp -p /root/prod-credentials.json /var/lib/terrace-environments/prod/inputs/credentials.json")
          # Neither can reach the other's gateway, database or the host.
          for source, target in [("staging", "10.231.1.2"), ("prod", "10.231.2.2"), ("staging", "10.231.2.1")]:
              for port in [22, 443, 5432]:
                  host.fail(f"nixos-container run {source} -- ${pkgs.netcat-openbsd}/bin/nc -z -w 2 {target} {port}")
          # A copied secret stops both the release and the start.
          host.succeed("terrace-environment check-secrets")
          host.succeed("cd /var/lib/terrace-environments && cp -p staging/backup/password /root/staging-password && cat prod/backup/password >/root/copied && install -m 0400 /root/copied staging/backup/password")
          refused = host.fail("terrace-environment release staging 2>&1")
          assert "staging backup/password equals prod backup/password" in refused, refused
          host.fail("systemctl start terrace-environments-distinct.service")
          host.succeed("cp -p /root/staging-password /var/lib/terrace-environments/staging/backup/password && systemctl start terrace-environments-distinct.service")

      with subtest("each environment has its own backup, unreadable with the other's password"):
          for name in HOSTS:
              inside(name, "terrace-backup init primary && systemctl start terrace-backup.service")
              assert client.succeed(f"ls /home/{name}/restic/snapshots | wc -l").strip() == "1"
          for name in HOSTS:
              password = host.succeed(f"cat /var/lib/terrace-environments/{name}/backup/password").strip()
              client.succeed(f"umask 077; echo {password} >/root/{name}.password")
          client.succeed("restic --no-cache -r /home/prod/restic --password-file /root/prod.password snapshots")
          client.fail("restic --no-cache -r /home/prod/restic --password-file /root/staging.password snapshots")

      def sandbox(command, timeout=1200):
          output = host.succeed("terrace-sandbox " + command, timeout=timeout)
          print(output.strip())
          return output

      def leaves_nothing(name):
          found = host.succeed(f"find / -xdev \\( -path /nix/store -o -path /proc -o -path /sys \\) -prune -o -name '*{name}*' -print | grep -v '/[.]{name}[.]lock$' || true").strip()
          assert found == "", found
          host.fail(f"machinectl show {name}")
          host.fail(f"ip link show ve-{name}")
          host.fail(f"systemctl is-active container@{name}.service")
          host.fail(f"grep -r {name} /var/lib/terrace-sandboxes/routes")
          client.fail(CURL + f"https://{SANDBOXES[name]['web']}/")

      with subtest("sandboxes: create, sign in, isolation"):
          sandbox(f"create 7 {SYSTEMS['7']}")
          trust_consistent(client, CA, SANDBOXES["pr-7"]["web"] + ":443", list(SANDBOXES["pr-7"].values()), "pr-7")
          headers = client.succeed(CURL + f"-D - -o /dev/null https://{SANDBOXES['pr-7']['web']}/events/").lower()
          assert "x-terrace-environment: pr-7" in headers and "x-robots-tag: noindex, nofollow" in headers, headers
          print("pr-7", protocol("pr-7", "test"))
          protocol("pr-7", "publish synthetic-only-sandbox")
          assert {name: event(name, "synthetic-only-sandbox") for name in ["prod", "staging", "pr-7"]} == {"prod": "404", "staging": "404", "pr-7": "200"}
          assert [event("pr-7", "synthetic-only-staging"), event("pr-7", "synthetic-only-prod"), event("pr-7", "synthetic-lawn-concert")] == ["404", "404", "200"]
          for target in ["10.231.1.2", "10.231.2.2", "10.231.101.1", "${nodes.client.networking.primaryIPAddress}"]:
              for port in [22, 443, 5432]:
                  host.fail(f"nixos-container run pr-7 -- ${pkgs.netcat-openbsd}/bin/nc -z -w 2 {target} {port}")

      with subtest("a hostile sandbox page cannot plant Keycloak cookies on staging or production"):
          users = json.loads(host.succeed("cat /var/lib/terrace-environments/staging/inputs/credentials.json"))["users"]
          settings = {"sandbox": SANDBOXES["pr-7"]["web"], "sibling": "sibling.${domain}", "environments": HOSTS,
                      "account": next(user for user in users if user["username"] == "local-member")}
          client.succeed(f"umask 077; echo {shlex.quote(json.dumps(settings))} >/root/cookies.json")
          print(client.succeed("python3 -B /etc/cookie-isolation.py /root/cookies.json 2>&1", timeout=600).strip())

      with subtest("sandboxes: update replaces the build and its data"):
          assert json.loads(sandbox(f"create 7 {SYSTEMS['7-updated']}"))["revision"] == NEW
          assert [event("pr-7", "synthetic-only-sandbox"), event("pr-7", "synthetic-lawn-concert")] == ["404", "200"]
          print("pr-7 updated", protocol("pr-7", "test"))

      with subtest("sandboxes: hard cap and refusals"):
          sandbox(f"create 8 {SYSTEMS['8']}")
          refused = host.fail(f"terrace-sandbox create 9 {SYSTEMS['9']} 2>&1")
          assert "All 2 sandboxes are in use" in refused, refused
          leaves_nothing("pr-9")
          assert "not built for pull request 9" in host.fail(f"terrace-sandbox create 9 {SYSTEMS['8']} 2>&1")
          assert [json.loads(line)["name"] for line in sandbox("list").splitlines()] == ["pr-7", "pr-8"]
          assert all(event(name, "synthetic-lawn-concert") == "200" for name in ["pr-7", "pr-8"])
          # Each in its own user namespace: neither is root on the host, nor the other's root.
          ranges = [int(inside(name, "cat /proc/self/uid_map").split()[1]) for name in ["pr-7", "pr-8"]]
          assert min(ranges) >= 65536 and abs(ranges[0] - ranges[1]) >= 65536, ranges

      with subtest("sandboxes: idle expiry by the timer, failed creation and destroy leave nothing"):
          host.succeed("systemctl is-active terrace-sandbox-reap.timer")
          host.succeed("test -s /var/log/nginx/sandbox-pr-8.log")
          # pr-8 was created and last used 13 hours ago; pr-7 was created then but used since.
          for name in ["pr-7", "pr-8"]:
              host.succeed(f"f=/var/lib/terrace-sandboxes/state/{name}.json; jq '.created -= 46800' $f >$f.tmp && mv $f.tmp $f")
          host.succeed("touch -d '13 hours ago' /var/log/nginx/sandbox-pr-8.log && systemctl start terrace-sandbox-reap.service")
          assert "Destroyed pr-8: idle." in host.succeed("journalctl -u terrace-sandbox-reap.service --no-pager")
          leaves_nothing("pr-8")
          assert event("pr-7", "synthetic-lawn-concert") == "200"
          # A sandbox whose certificate is missing cannot release; nothing of it stays.
          host.succeed("mv /var/lib/terrace-environments/sandbox-tls/key.pem /root/key.pem")
          host.fail(f"terrace-sandbox create 9 {SYSTEMS['9']}", timeout=1200)
          host.succeed("mv /root/key.pem /var/lib/terrace-environments/sandbox-tls/key.pem")
          leaves_nothing("pr-9")
          # A crash of the host's own state is found too: a container nobody recorded.
          host.succeed("rm /var/lib/terrace-sandboxes/state/pr-7.json && systemctl start terrace-sandbox-reap.service")
          leaves_nothing("pr-7")
          sandbox(f"create 8 {SYSTEMS['8']}")
          assert sandbox("destroy 8").strip() == "Destroyed."
          leaves_nothing("pr-8")
          assert sandbox("destroy 8").strip() == "Nothing to destroy."
          assert sandbox("list") == ""

      with subtest("tools/website-promote prod gives production staging's identical build"):
          before = status()
          host.succeed("/run/booted-system/specialisation/promoted/bin/switch-to-configuration test", timeout=900)
          host.wait_for_unit("container@prod.service", timeout=900)
          # Deployed but not released: the old schema is not served by the new code.
          assert code(f"https://{HOSTS['prod']['web']}/") == "502"
          release("prod")
          after = status()
          assert after["prod"]["released"] == NEW
          assert [after["prod"]["web"], after["prod"]["cms"]] == [before["staging"]["web"], before["staging"]["cms"]]
          running = {name: inside(name, "for unit in terrace-web terrace-cms; do systemctl show $unit -p WorkingDirectory --value; done") for name in HOSTS}
          assert running["prod"] == running["staging"], running
          # Production's own data survived; staging's never arrived.
          assert [event("prod", "synthetic-only-prod"), event("prod", "synthetic-only-staging")] == ["200", "404"]
          print("prod after promotion", protocol("prod", "test", "-promoted"))
          protocol("prod", "publish synthetic-after-promotion")

      with subtest("tools/website-promote rollback needs the saved database and restores it"):
          host.succeed("/run/booted-system/specialisation/rolledback/bin/switch-to-configuration test", timeout=900)
          host.wait_for_unit("container@prod.service", timeout=900)
          refused = host.fail("terrace-environment release prod 2>&1", timeout=300)
          assert "Refused: the database has 2 migration(s)" in refused, refused
          release("prod", "--restore-database")
          rolled = status()["prod"]
          assert rolled["released"] == OLD and [rolled["web"], rolled["cms"]] == [before["prod"]["web"], before["prod"]["cms"]], rolled
          assert [event("prod", "synthetic-only-prod"), event("prod", "synthetic-after-promotion")] == ["200", "404"]
          replaced = database("prod", "select datname from pg_database where datname like 'terrace_cms_replaced_%'", "postgres")
          assert database("prod", "select count(*) from events where slug = 'synthetic-after-promotion'", replaced) == "1"
          print("prod after rollback", protocol("prod", "test", "-rolledback"))
          assert event("staging", "synthetic-only-staging") == "200" and status()["staging"]["released"] == NEW

      with subtest("stop"):
          host.succeed("systemctl stop container@prod.service container@staging.service nginx.service")
    '';
  }
