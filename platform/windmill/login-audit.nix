# Install, read and prune the source build's sign-in audit as postgres.
{
  pkgs,
  postgresql,
}: let
  # The application role owns this database and could set its search path. These
  # commands run as postgres, so resolve every unqualified name in pg_catalog.
  psql = "${pkgs.coreutils}/bin/env PGOPTIONS=-csearch_path=pg_catalog ${postgresql}/bin/psql -w -XqAt -v ON_ERROR_STOP=1 -h /run/postgresql -d terrace_windmill";
  asPostgres = "${pkgs.util-linux}/bin/runuser -u postgres --";
  # Keep the two files together so the setup can include the guard.
  statements = pkgs.runCommand "terrace-windmill-login-audit" {} ''
    install -Dm0444 ${./login-audit.sql} $out/login-audit.sql
    install -Dm0444 ${./login-audit-guard.sql} $out/login-audit-guard.sql
  '';
in {
  setup = pkgs.writeShellScript "terrace-windmill-login-audit-setup" ''
    ${asPostgres} ${psql} -f ${statements}/login-audit.sql >/dev/null 2>&1 || {
      echo 'Windmill sign-in audit is not available; the server stays stopped.' >&2
      exit 1
    }
  '';
  prune = pkgs.writeShellScript "terrace-windmill-login-audit-prune" ''
    exec ${psql} -v days="$1" <<'SQL'
    BEGIN;
    \i ${statements}/login-audit-guard.sql
    DELETE FROM terrace_audit.windmill_login WHERE at < now() - make_interval(days => :'days'::int);
    COMMIT;
    SQL
  '';
  report = pkgs.writeShellScriptBin "terrace-windmill-logins" ''
    # Root-only. Prints one JSON object per sign-in, newest first.
    case "''${1:-50}" in
      *[!0-9]* | "" | ?????*) echo 'usage: terrace-windmill-logins [1-9999]' >&2; exit 2 ;;
    esac
    exec ${asPostgres} ${psql} -v count="''${1:-50}" <<'SQL'
    BEGIN;
    \i ${statements}/login-audit-guard.sql
    SELECT row_to_json(login) FROM
      (SELECT * FROM terrace_audit.windmill_login ORDER BY id DESC LIMIT :'count'::int) login;
    COMMIT;
    SQL
  '';
}
