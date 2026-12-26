# A script that fails when a database already holds a migration this release does not know: a newer release changed it,
# and starting the older server would run old code on the new schema. An empty database passes. Run it as root, before
# anything of the application starts.
{
  pkgs,
  postgresql,
  unit,
  database,
  table,
  # SQL condition on a row of `table` that this release knows.
  known,
}:
pkgs.writeShellScript "${unit}-refuse-newer" ''
  set -euo pipefail
  query() { ${pkgs.util-linux}/bin/runuser -u postgres -- ${postgresql}/bin/psql -XAtqw -v ON_ERROR_STOP=1 -d ${database}; }
  # Assigned first: a query that fails inside a condition would count as "no table" and let the server start.
  exists=$(echo "SELECT to_regclass('public.${table}') IS NOT NULL" | query)
  test "$exists" = t || exit 0
  unknown=$(query <${pkgs.writeText "${unit}-unknown.sql" ''SELECT count(*) FROM public."${table}" WHERE NOT (${known});''})
  if test "$unknown" != 0; then
    # The units drop their own output because it could carry a value; this line cannot.
    echo 'A newer release changed this database; nothing was started or changed. Restore the backup taken before that update.' \
      | ${pkgs.systemd}/bin/systemd-cat --identifier=${unit}
    exit 1
  fi
''
