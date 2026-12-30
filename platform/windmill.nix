{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.terrace.windmill;
  source = cfg.sourceBuild.enable;
  release = builtins.fromJSON (builtins.readFile ./windmill/release.json);
  pin =
    if source
    then
      builtins.fromJSON (builtins.readFile ./windmill/source/release.json)
      // {
        # Every rebuilt image needs an explicit migration, as with a changed digest.
        imageDigest = builtins.unsafeDiscardStringContext (baseNameOf (toString imageFile));
      }
    else release;
  image = "${pin.imageName}:${pin.version}";
  imageFile =
    if source
    then cfg.sourceBuild.image
    else import ./windmill/image.nix {inherit pkgs;};
  subjectsRuntime = "/run/terrace-windmill-subjects";
  subjectsMount = "/run/terrace-keycloak-subjects";
  loginAudit = import ./windmill/login-audit.nix {
    inherit pkgs;
    postgresql = config.services.postgresql.package;
  };
  bindingPrograms = pkgs.runCommand "terrace-windmill-binding-programs" {} ''
    mkdir -p $out
    cp ${./windmill/bindings.py} $out/bindings.py
    cp ${./windmill/recovery.py} $out/recovery.py
  '';
  bindingsPackage = pkgs.writeShellScriptBin "terrace-windmill-bindings" ''
    export PATH=${lib.makeBinPath [pkgs.util-linux pkgs.systemd config.services.postgresql.package]}
    exec ${pkgs.coreutils}/bin/timeout --kill-after=5 60 ${pkgs.python3}/bin/python3 -B ${bindingPrograms}/bindings.py \
      ${lib.escapeShellArgs [cfg.inputsDirectory cfg.bindingsDirectory subjectsRuntime (toString cfg.uid)]} "$@"
  '';
  sessionsPackage = pkgs.writeShellScriptBin "terrace-windmill-end-sessions" ''
    export PATH=${lib.makeBinPath [pkgs.util-linux pkgs.systemd config.services.postgresql.package]}
    exec ${pkgs.coreutils}/bin/timeout --kill-after=5 60 ${pkgs.python3}/bin/python3 -B ${./windmill/sessions.py} "$@"
  '';
  membershipPython = import ./windmill-functional/membership-python.nix {inherit pkgs;};
  membershipWheels = (builtins.fromJSON (builtins.readFile ./windmill-functional/membership-wheels.json)).wheels;
  user = "terrace_windmill";
  server = "podman-terrace-windmill-server.service";
  worker = "podman-terrace-windmill-worker.service";
  origin = "https://${cfg.hostname}";
  databaseURL = "postgresql://${user}@localhost/${user}?host=/run/postgresql";
  ready = "/run/terrace-windmill-ready";
  marker = "/var/lib/terrace-windmill/migrated-image";
  backgroundSQL = lib.concatMapStringsSep "," (name: "'${name}'") pin.backgroundMigrations;
  validPath = value:
    builtins.match "/[a-zA-Z0-9][a-zA-Z0-9/_.-]*" value
    != null
    && !(lib.hasPrefix "/nix/store" value)
    && !(lib.hasInfix "//" value)
    && !(lib.hasSuffix "/" value)
    && lib.all (v: v != "." && v != "..") (lib.splitString "/" value);
  readAutoInvite = pkgs.writeShellScript "windmill-read-auto-invite" ''
    exec ${pkgs.util-linux}/bin/runuser -u ${user} -- ${config.services.postgresql.package}/bin/psql \
      -wXqAt -v ON_ERROR_STOP=1 -h /run/postgresql -d ${user} \
      -c "SELECT jsonb_build_object('workspace_id', workspace_id, 'auto_invite', auto_invite) FROM public.workspace_settings WHERE workspace_id = 'terrace'"
  '';
  helpers = pkgs.runCommand "terrace-windmill-helpers" {} ''
    mkdir -p $out
    cp ${readAutoInvite} $out/read-auto-invite
    cp ${./windmill/bootstrap.ts} $out/bootstrap.ts
    cp ${./windmill/policy.ts} $out/policy.ts
    cp ${./windmill/provider.ts} $out/provider.ts
  '';
  bootstrapInvocation = "${lib.optionalString source "${pkgs.coreutils}/bin/env TERRACE_WINDMILL_VERIFY_AUTO_INVITE_ONLY=1 "}${pkgs.bun}/bin/bun --no-env-file ${helpers}/bootstrap.ts ${lib.escapeShellArg (cfg.inputsDirectory + "/bootstrap.json")} ${toString cfg.port} ${lib.escapeShellArg origin} ${toString cfg.jobRetentionDays}";
  lockedBootstrap = pkgs.writeShellScript "terrace-windmill-bootstrap-owned" ''
    rm -f ${ready}
    echo 'Windmill launcher stage: ownership acquired' >&2
    exec ${bootstrapInvocation}
  '';
  bootstrapPackage = pkgs.writeShellScriptBin "terrace-windmill-bootstrap" ''
    # One root-private ownership lock spans input validation, reconciliation and
    # failure/readiness cleanup. --no-fork keeps it with the owning Bun process.
    umask 077
    echo 'Windmill launcher stage: waiting for ownership' >&2
    exec ${pkgs.util-linux}/bin/flock --exclusive --timeout 30 --conflict-exit-code 75 --no-fork \
      /run/terrace-windmill-bootstrap.lock ${lockedBootstrap}
  '';
  bootstrap = "${bootstrapPackage}/bin/terrace-windmill-bootstrap";
  recoveryPackage = pkgs.writeShellScriptBin "terrace-windmill-inspect" ''
    exec ${pkgs.coreutils}/bin/timeout --kill-after=5 45 ${pkgs.python3}/bin/python3 ${./windmill/recovery.py} ${lib.escapeShellArg cfg.inputsDirectory} ${toString cfg.port}
  '';
  commonEnvironment = {
    DATABASE_URL = databaseURL;
    SERVER_BIND_ADDR = "127.0.0.1";
    BASE_URL = origin;
    RUST_LOG = "warn";
    HOME = "/tmp";
    SSL_CERT_FILE = "/run/terrace-ca.crt";
    NUM_WORKERS = "1";
    KEEP_JOB_DIR = "false";
    FAVOR_UNSHARE_PID = "false";
    DISABLE_NSJAIL = "true";
  };
  commonOptions = ["--network=host" "--userns=host" "--read-only" "--cap-drop=ALL" "--security-opt=no-new-privileges" "--pids-limit=256" "--cpus=1" "--memory=1536m"];
  workerMounts = import ./windmill/worker-mounts.nix {inherit image;};
  temporaryOptions = mode:
    if mode == "worker" && !source
    then workerMounts
    else ["--tmpfs=/tmp:rw,nodev,nosuid,mode=1777,size=512m,notmpcopyup"];
  container = mode: {
    inherit image imageFile;
    pull = "never";
    autoStart = false;
    user = "${toString cfg.uid}:${toString cfg.uid}";
    privileged = false;
    volumes =
      ["/run/postgresql:/run/postgresql:ro" "${cfg.identityCaFile}:/run/terrace-ca.crt:ro"]
      ++ lib.optional (source && mode == "server") "${subjectsRuntime}:${subjectsMount}:ro";
    extraOptions =
      commonOptions
      ++ temporaryOptions mode
      ++ lib.optional (config.terrace.identity.enable or false) "--add-host=${config.terrace.identity.hostname}:127.0.0.1"
      ++ lib.optional (mode == "worker" && cfg.membershipRuntime) "--volume=${membershipPython}:/run/terrace-membership-python:ro";
    environment =
      commonEnvironment
      // {
        MODE = mode;
        SKIP_MIGRATION = "true";
        PORT = toString (
          if mode == "server"
          then cfg.port
          else cfg.port + 1
        );
        # Leave a connection for policy verification even when both pools are full.
        DATABASE_CONNECTIONS =
          if mode == "server"
          then "5"
          else "4";
      }
      // lib.optionalAttrs (source && mode == "server") {
        TERRACE_WINDMILL_KEYCLOAK_ISSUER = cfg.sourceBuild.issuer;
        TERRACE_WINDMILL_KEYCLOAK_SUBJECTS_FILE = "${subjectsMount}/subjects.json";
        DISABLE_RESPONSE_LOGS = "true";
      }
      // lib.optionalAttrs (mode == "worker" && cfg.membershipRuntime) {
        # Supported native worker settings: skip only these exact preprovided
        # lock rows and use this immutable SDK closure, without runtime PyPI.
        ADDITIONAL_PYTHON_PATHS = "/run/terrace-membership-python";
        PIP_LOCAL_DEPENDENCIES = lib.concatMapStringsSep "," (row: "^${row.name}==${lib.replaceStrings ["."] ["[.]"] row.version}$") membershipWheels;
      };
  };
  serviceLimits = {
    LogNamespace = "terrace-apps";
    UMask = "0077";
    MemoryMax = "2G";
    CPUQuota = "100%";
    TasksMax = 384;
    TimeoutStartSec = lib.mkForce 900;
    TimeoutStopSec = lib.mkForce 45;
    RestartSec = 10;
  };
  waitHTTP = port: ''
    ${pkgs.curl}/bin/curl --fail --silent --output /dev/null --connect-timeout 1 --max-time 3 \
      --retry 60 --retry-connrefused --retry-delay 1 --retry-max-time 120 \
      http://127.0.0.1:${toString port}/api/version 2>/dev/null
  '';
  gateway = config.services.nginx.virtualHosts.${cfg.hostname}.locations."/";
  refuseNewer = import ./refuse-newer-database.nix {
    inherit pkgs;
    postgresql = config.services.postgresql.package;
    unit = "terrace-windmill-migrate";
    database = user;
    table = "_sqlx_migrations";
    # Not the newest number: a release may add a migration numbered below one that an earlier release already has.
    known =
      if source
      then "version = ANY (string_to_array(btrim(pg_read_file('${cfg.sourceBuild.migrations}'), E'\\n'), E'\\n')::bigint[])"
      else "version <= ${toString pin.latestMigration}";
  };
  migration = pkgs.writeShellScript "terrace-windmill-migrate" ''
    set -euo pipefail
    rm -f ${marker} ${ready}
    ${refuseNewer}
    cleanup() { ${pkgs.podman}/bin/podman rm --force --ignore --cidfile "$RUNTIME_DIRECTORY/id" >/dev/null 2>&1 || true; }
    trap cleanup EXIT
    echo 'Windmill migration stage: image load' >&2
    ${pkgs.podman}/bin/podman load --input ${imageFile} >/dev/null
    echo 'Windmill migration stage: original server start' >&2
    ${pkgs.podman}/bin/podman run --detach --rm --log-driver=journald --cidfile "$RUNTIME_DIRECTORY/id" \
      --name terrace-windmill-migration --pull=never \
      ${lib.escapeShellArgs (commonOptions ++ temporaryOptions "server")} --user=${toString cfg.uid}:${toString cfg.uid} \
      --volume /run/postgresql:/run/postgresql:ro \
      --env DATABASE_URL=${lib.escapeShellArg databaseURL} --env DATABASE_CONNECTIONS=6 \
      --env MODE=server --env PORT=${toString (cfg.port + 2)} --env SERVER_BIND_ADDR=127.0.0.1 \
      --env RUST_LOG=warn --env HOME=/tmp \
      ${lib.escapeShellArg image} >/dev/null
    echo 'Windmill migration stage: HTTP readiness' >&2
    ${waitHTTP (cfg.port + 2)}
    echo 'Windmill migration stage: complete schema ledger' >&2
    # Windmill starts three resumable background migrations after its SQLx ledger.
    # Do not mark this release migrated merely because its HTTP port opened.
    for attempt in $(seq 1 120); do
      complete=$(${pkgs.util-linux}/bin/runuser -u ${user} -- ${config.services.postgresql.package}/bin/psql -wXAt -h /run/postgresql -d ${user} \
        -c "SELECT (SELECT bool_and(success) AND max(version)=${toString pin.latestMigration} FROM _sqlx_migrations) AND (SELECT count(*)=${toString (builtins.length pin.backgroundMigrations)} FROM windmill_migrations WHERE name IN (${backgroundSQL}))" 2>/dev/null || true)
      if test "$complete" = t; then
        printf '%s\n' ${lib.escapeShellArg pin.imageDigest} >${marker}
        exit 0
      fi
      sleep 1
    done
    echo 'Windmill migration ledger/background gate failed; runtime remains closed.' >&2
    exit 1
  '';
in {
  imports = [./security-fixes/module.nix ./backup.nix ./monitor.nix];
  options.terrace.windmill = {
    enable = lib.mkEnableOption "optional unchanged Windmill CE server/worker prototype";
    sourceBuild = {
      enable = lib.mkEnableOption "the Nix-built public source candidate with Terrace's Keycloak sign-in";
      image = lib.mkOption {
        type = lib.types.package;
        default = (import ./windmill/source/default.nix).image;
        defaultText = lib.literalExpression "(import ./windmill/source/default.nix).image";
        description = "Docker archive built by the source recipe.";
      };
      migrations = lib.mkOption {
        type = lib.types.package;
        internal = true;
        default = (import ./windmill/source/default.nix).migrations;
        defaultText = lib.literalExpression "(import ./windmill/source/default.nix).migrations";
        description = "The migration numbers of the image's release, one a line.";
      };
      issuer = lib.mkOption {
        type = lib.types.str;
        default = "https://${config.terrace.identity.hostname}/realms/terrace";
        defaultText = lib.literalExpression ''"https://''${config.terrace.identity.hostname}/realms/terrace"'';
        description = "Exact Keycloak issuer. It must match bootstrap.json and the approved bindings.";
      };
      loginAuditRetentionDays = lib.mkOption {
        type = lib.types.ints.between 30 3650;
        default = 400;
        description = "Days to keep individual sign-in records.";
      };
    };
    jobRetentionDays = lib.mkOption {
      # 30 is the community build's own maximum.
      type = lib.types.ints.between 1 30;
      default = 7;
      description = ''
        Days to keep finished jobs with their inputs, results and logs. They can hold personal data, such as the
        webhooks of signed documents. Every start sets it again. Windmill deletes older jobs for good.
      '';
    };
    membershipRuntime = lib.mkEnableOption "pinned offline Python SDKs for the reviewed synthetic membership workload";
    releaseIdentity = lib.mkOption {
      type = lib.types.str;
      readOnly = true;
      internal = true;
      default = pin.imageDigest;
      description = "The release an explicit migration records; the service starts only for the recorded one.";
    };
    hostname = lib.mkOption {type = lib.types.str;};
    port = lib.mkOption {
      type = lib.types.port;
      default = 18001;
    };
    uid = lib.mkOption {
      type = lib.types.int;
      default = 44123;
      description = "Dedicated host/container UID for peer authentication and scoped egress.";
    };
    inputsDirectory = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/terrace-windmill-inputs";
    };
    bindingsDirectory = lib.mkOption {
      type = lib.types.str;
      default = cfg.inputsDirectory;
      defaultText = lib.literalExpression "config.terrace.windmill.inputsDirectory";
      description = "Root-owned 0700 directory of the approved Keycloak subjects. State, always backed up.";
    };
    certificateFile = lib.mkOption {type = lib.types.str;};
    certificateKeyFile = lib.mkOption {type = lib.types.str;};
    identityCaFile = lib.mkOption {
      type = lib.types.str;
      default = "/etc/ssl/certs/ca-certificates.crt";
      description = "Readable runtime PEM trust bundle for the identity issuer, mounted read-only.";
    };
    manageDatabase = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Disable only for a restored isolated local PostgreSQL database/roles.";
    };
  };
  config = lib.mkIf cfg.enable {
    system.terraceSecurityFixes.enable = true;
    assertions = [
      {
        assertion = pkgs.stdenv.hostPlatform.system == "x86_64-linux" && cfg.port >= 1024 && cfg.port <= 65533 && cfg.uid >= 10000 && cfg.uid <= 60000;
        message = "Windmill requires Linux amd64 and dedicated unprivileged port/UID ranges.";
      }
      {
        assertion = builtins.match "([a-z0-9]([a-z0-9-]*[a-z0-9])?\\.)+[a-z][a-z0-9-]*" cfg.hostname != null && !(lib.hasSuffix ".localhost" cfg.hostname);
        message = "Windmill requires a canonical DNS hostname.";
      }
      {
        assertion = lib.all validPath [cfg.inputsDirectory cfg.bindingsDirectory cfg.certificateFile cfg.certificateKeyFile cfg.identityCaFile];
        message = "Windmill inputs must use normalized external absolute runtime paths.";
      }
    ];
    environment.systemPackages = [bootstrapPackage recoveryPackage sessionsPackage] ++ lib.optionals source [bindingsPackage loginAudit.report];
    users.groups.${user}.gid = cfg.uid;
    users.users.${user} = {
      isSystemUser = true;
      group = user;
      uid = cfg.uid;
    };
    services.postgresql = lib.mkIf cfg.manageDatabase {
      enable = true;
      ensureDatabases = [user];
      ensureUsers = [
        {
          name = user;
          ensureDBOwnership = true;
        }
      ];
      settings = {
        listen_addresses = lib.mkDefault "127.0.0.1";
        max_connections = lib.mkDefault 40;
        shared_buffers = lib.mkDefault "64MB";
      };
    };
    systemd.services.postgresql.serviceConfig = lib.mkIf cfg.manageDatabase {
      MemoryMax = lib.mkDefault "1G";
      CPUQuota = lib.mkDefault "200%";
    };
    systemd.services.terrace-windmill-db = lib.mkIf cfg.manageDatabase {
      requires = ["postgresql.target"];
      after = ["postgresql.target"];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        User = "postgres";
        StandardOutput = "null";
        StandardError = "null";
        TimeoutStartSec = 30;
      };
      script = ''
        set -euo pipefail
        # The application role owns this database and could change its search path.
        PGOPTIONS='-c search_path=pg_catalog' ${config.services.postgresql.package}/bin/psql -X -v ON_ERROR_STOP=1 -d ${user} <<'SQL'
        DO $$ BEGIN
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='windmill_user') THEN CREATE ROLE windmill_user NOLOGIN; END IF;
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='windmill_admin') THEN CREATE ROLE windmill_admin NOLOGIN BYPASSRLS; END IF;
          IF EXISTS (SELECT FROM pg_roles WHERE rolname IN ('windmill_user','windmill_admin') AND (rolcanlogin OR rolsuper OR rolcreaterole OR rolcreatedb)) OR
             NOT (SELECT rolbypassrls FROM pg_roles WHERE rolname='windmill_admin') OR
             (SELECT rolbypassrls FROM pg_roles WHERE rolname='windmill_user') THEN
            RAISE EXCEPTION 'Windmill existing group role policy rejected';
          END IF;
        END $$;
        ALTER ROLE terrace_windmill CONNECTION LIMIT 10;
        GRANT windmill_user TO windmill_admin;
        GRANT windmill_admin, windmill_user TO ${user};
        GRANT ALL PRIVILEGES ON DATABASE ${user} TO windmill_user;
        GRANT USAGE ON SCHEMA public TO windmill_admin, windmill_user;
        SQL
      '';
    };
    virtualisation.oci-containers = {
      backend = "podman";
      containers.terrace-windmill-server = container "server";
      containers.terrace-windmill-worker = container "worker";
    };
    systemd.services.terrace-windmill-migrate = {
      requires = ["postgresql.target"] ++ lib.optional cfg.manageDatabase "terrace-windmill-db.service";
      after = ["postgresql.target" server worker "terrace-windmill-bootstrap.service"] ++ lib.optional cfg.manageDatabase "terrace-windmill-db.service";
      conflicts = [server worker "terrace-windmill-bootstrap.service"];
      serviceConfig =
        serviceLimits
        // {
          Type = "oneshot";
          Environment = "PODMAN_SYSTEMD_UNIT=%n";
          ExecStart = migration;
          ExecStopPost = "${pkgs.podman}/bin/podman rm --force --ignore --cidfile=/run/terrace-windmill-migrate/id";
          StateDirectory = "terrace-windmill";
          StateDirectoryMode = "0700";
          RuntimeDirectory = "terrace-windmill-migrate";
          TimeoutStartSec = 900;
        };
    };
    systemd.services.terrace-windmill-login-audit-prune = lib.mkIf source {
      after = ["postgresql.target"];
      unitConfig.Requisite = ["postgresql.target"];
      serviceConfig = {
        Type = "oneshot";
        User = "postgres";
        ExecStart = "${loginAudit.prune} ${toString cfg.sourceBuild.loginAuditRetentionDays}";
        TimeoutStartSec = 60;
      };
    };
    systemd.timers.terrace-windmill-login-audit-prune = lib.mkIf source {
      wantedBy = ["timers.target"];
      timerConfig = {
        OnCalendar = "daily";
        RandomizedDelaySec = "1h";
        Persistent = true;
      };
    };
    systemd.services.podman-terrace-windmill-server = {
      requires = ["postgresql.target"] ++ lib.optional cfg.manageDatabase "terrace-windmill-db.service";
      after = ["postgresql.target"] ++ lib.optional cfg.manageDatabase "terrace-windmill-db.service";
      bindsTo = ["postgresql.service"];
      unitConfig = {
        StartLimitIntervalSec = 600;
        StartLimitBurst = 3;
      };
      serviceConfig = serviceLimits;
      preStart = lib.mkBefore ''
        rm -f ${ready}
        test -f ${marker} && test "$(cat ${marker})" = ${lib.escapeShellArg pin.imageDigest} || { echo 'Explicit Windmill migration is required.' >&2; exit 1; }
        ${lib.optionalString source ''
          ${loginAudit.setup}
          ${bindingsPackage}/bin/terrace-windmill-bindings install
        ''}
      '';
      postStart = ''
        echo 'Windmill runtime stage: HTTP readiness' >&2
        if ! (
          ${waitHTTP cfg.port}
        ); then
          status=$(${pkgs.curl}/bin/curl --silent --output /dev/null --write-out '%{http_code}' --connect-timeout 1 --max-time 3 http://127.0.0.1:${toString cfg.port}/api/version 2>/dev/null || true)
          case "$status" in [0-9][0-9][0-9]) echo "Windmill runtime HTTP status: $status" >&2;; esac
          exit 1
        fi
        echo 'Windmill runtime stage: protected bootstrap' >&2
        ${bootstrap}
      '';
      postStop = "rm -f ${ready}";
    };
    systemd.services.podman-terrace-windmill-worker = {
      requires = [server];
      after = [server];
      bindsTo = [server];
      unitConfig = {
        StartLimitIntervalSec = 600;
        StartLimitBurst = 3;
      };
      serviceConfig = serviceLimits;
    };
    systemd.services.terrace-windmill-bootstrap = {
      requires = [server];
      after = [server];
      bindsTo = [server];
      partOf = [server];
      serviceConfig =
        serviceLimits
        // {
          Type = "oneshot";
          ExecStart = bootstrap;
          TimeoutStartSec = 120;
          ExecStopPost = pkgs.writeShellScript "terrace-windmill-bootstrap-stop" ''
            if test "$SERVICE_RESULT" != success; then rm -f ${ready}; fi
          '';
        };
    };
    environment.etc."systemd/journald@terrace-apps.conf".text = ''
      [Journal]
      Storage=volatile
      RuntimeMaxUse=16M
      RuntimeMaxFileSize=4M
      MaxRetentionSec=1day
      ForwardToSyslog=no
      ForwardToConsole=no
      ForwardToWall=no
    '';
    # Native host service UID only; other host/cluster traffic is unchanged.
    networking.firewall.extraCommands = ''
      iptables -w -A OUTPUT -m owner --uid-owner ${toString cfg.uid} ! -d 127.0.0.0/8 -j REJECT
      ip6tables -w -A OUTPUT -m owner --uid-owner ${toString cfg.uid} ! -d ::1/128 -j REJECT
    '';
    networking.firewall.extraStopCommands = ''
      iptables -w -D OUTPUT -m owner --uid-owner ${toString cfg.uid} ! -d 127.0.0.0/8 -j REJECT 2>/dev/null || true
      ip6tables -w -D OUTPUT -m owner --uid-owner ${toString cfg.uid} ! -d ::1/128 -j REJECT 2>/dev/null || true
    '';
    services.nginx = {
      enable = true;
      virtualHosts.${cfg.hostname} = {
        onlySSL = true;
        sslCertificate = "/run/credentials/nginx.service/terrace-windmill-cert";
        sslCertificateKey = "/run/credentials/nginx.service/terrace-windmill-key";
        extraConfig = ''
          access_log off;
          add_header Cache-Control "private, no-store" always;
          if ($ssl_server_name != ${cfg.hostname}) { return 421; }
          if ($host != ${cfg.hostname}) { return 421; }
          if (!-f ${ready}) { return 503; }
        '';
        locations."~ ^/api/auth/${
          if source
          then "(login|login_link)"
          else "login"
        }(/|$)".return = "403";
        # The callback page carries a one-time code in its query string. Without
        # this policy its asset requests repeat the code as their referrer.
        locations."= /user/login_callback/keycloak" = {
          inherit (gateway) proxyPass recommendedProxySettings;
          extraConfig =
            gateway.extraConfig
            + ''
              error_log /dev/null crit;
              add_header Referrer-Policy "no-referrer" always;
            '';
        };
        locations."/" = {
          proxyPass = "http://127.0.0.1:${toString cfg.port}";
          recommendedProxySettings = false;
          extraConfig = ''
            proxy_set_header Host ${cfg.hostname};
            proxy_set_header X-Forwarded-Host ${cfg.hostname};
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header X-Forwarded-Port 443;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header Forwarded "";
            proxy_cache off;
            proxy_hide_header Cache-Control;
            proxy_hide_header Expires;
            proxy_hide_header CDN-Cache-Control;
            proxy_hide_header Cloudflare-CDN-Cache-Control;
            proxy_hide_header Surrogate-Control;
            add_header Cache-Control "private, no-store" always;
            proxy_connect_timeout 5s;
            proxy_read_timeout 30s;
          '';
        };
      };
    };
    systemd.services.nginx.serviceConfig = {
      LoadCredential = ["terrace-windmill-cert:${cfg.certificateFile}" "terrace-windmill-key:${cfg.certificateKeyFile}"];
      LogNamespace = "terrace-apps";
    };
    networking.firewall.allowedTCPPorts = [443];
    terrace.backup = lib.mkIf config.terrace.backup.enable {
      postgresql.databases = lib.mkIf cfg.manageDatabase [user];
      extraPaths =
        {windmill-state = "/var/lib/terrace-windmill";}
        # Inputs in memory come from the host's encrypted secrets, not from a backup.
        // lib.optionalAttrs (!(lib.hasPrefix "/run/" cfg.inputsDirectory)) {windmill-inputs = cfg.inputsDirectory;}
        // lib.optionalAttrs (cfg.bindingsDirectory != cfg.inputsDirectory) {windmill-bindings = cfg.bindingsDirectory;};
    };
  };
}
