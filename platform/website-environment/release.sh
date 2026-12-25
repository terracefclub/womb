# Release this environment's configured website build (docs/website-environments.md).
# Generated settings: TARGET (revision), MIGRATIONS (array), MIGRATIONS_KNOWN, SYNTHETIC.
restore=0
case "${1:-}" in
  "") ;;
  --restore-database) restore=1 ;;
  *) echo "usage: terrace-environment-release [--restore-database]" >&2; exit 2 ;;
esac
umask 077
marker=/var/lib/terrace-cms/migrated-revision
copies=/var/lib/terrace-environment-releases
pending=$copies/pending
mkdir -p "$copies"
exec 9>"$copies/.lock"
flock -n 9 || { echo "Another release is running." >&2; exit 1; }
as_postgres() { runuser -u postgres -- "$@"; }
sql() { as_postgres psql -XAtq -v ON_ERROR_STOP=1 -d "$1" -c "$2"; }
stop_applications() {
  systemctl stop terrace-cms-sweep.timer terrace-cms-sweep.service terrace-web.service terrace-cms.service
}

systemctl start postgresql.target keycloak.service nginx.service
current=""
if [[ -f $marker ]]; then current=$(<"$marker"); fi
# The CMS's account can write this file, and the name becomes part of a path below.
if [[ -n $current && ! $current =~ ^[0-9a-f]{40}$ ]]; then
  echo "Refused: $marker does not name a revision." >&2
  exit 3
fi

# Applied migrations, one per line. A failed query stops the release: it must never look like an empty ledger.
present=$(sql terrace_cms "select to_regclass('public.payload_migrations') is not null")
applied=""
if [[ $present == t ]]; then applied=$(sql terrace_cms "select name from payload_migrations where batch > 0 order by id"); fi

# Counts the migrations on standard input that this release does not know.
unknown_migrations() {
  local name known found count=0
  while IFS= read -r name; do
    [[ -n $name ]] || continue
    found=0
    for known in "${MIGRATIONS[@]}"; do
      if [[ $name == "$known" ]]; then found=1; fi
    done
    if [[ $found == 0 ]]; then count=$((count + 1)); fi
  done
  echo "$count"
}
unknown=0
if [[ $MIGRATIONS_KNOWN == 1 ]]; then unknown=$(unknown_migrations <<<"$applied"); fi

# From here to a completed migration the database may match no release: `pending`
# keeps the applications off and keeps a repeated run from saving that state as a good copy.
if ((unknown)); then
  if [[ $restore == 0 ]]; then
    echo "Refused: the database has $unknown migration(s) this release does not know." >&2
    echo "To go back, run again with --restore-database; changes made since that copy stay only in the replaced database." >&2
    exit 3
  fi
  # The newest saved copy this release can run on.
  copy=""
  while IFS= read -r candidate; do
    if [[ $(unknown_migrations <"$copies/$candidate/migrations") == 0 ]]; then
      copy="$copies/$candidate/terrace_cms.dump"
      break
    fi
  done < <(find "$copies" -mindepth 2 -maxdepth 2 -name terrace_cms.dump -printf '%T@ %h\n' | sort -rn | sed 's/^[^ ]* //; s|.*/||')
  if [[ -z $copy ]] || ! as_postgres pg_restore --list <"$copy" >/dev/null; then
    echo "Refused: no readable database copy that this release can run on." >&2
    exit 3
  fi
  touch "$pending"
  stop_applications
  sql postgres "drop database if exists terrace_cms_restoring"
  sql postgres "create database terrace_cms_restoring owner terrace_cms"
  as_postgres pg_restore --exit-on-error --single-transaction -d terrace_cms_restoring <"$copy"
  replaced="terrace_cms_replaced_$(date -u +%Y%m%d%H%M%S)"
  sql postgres "begin; alter database terrace_cms rename to $replaced; alter database terrace_cms_restoring rename to terrace_cms; commit"
  echo "Restored the database copy saved $(date -u -r "$copy" +%FT%TZ); the replaced database is kept as $replaced."
elif [[ -n $current && $current != "$TARGET" && ! -e $pending ]]; then
  # What the outgoing release leaves behind, for a rollback to it.
  stop_applications
  mkdir -p "$copies/$current"
  as_postgres pg_dump -Fc terrace_cms >"$copies/$current/terrace_cms.dump.new"
  printf '%s\n' "$applied" >"$copies/$current/migrations"
  mv "$copies/$current/terrace_cms.dump.new" "$copies/$current/terrace_cms.dump"
fi

systemctl reset-failed terrace-cms-migrate.service terrace-cms.service terrace-web.service 2>/dev/null || true
if [[ $current != "$TARGET" || -e $pending ]]; then
  touch "$pending"
  systemctl start terrace-cms-migrate.service
  rm "$pending"
fi
systemctl start terrace-cms.service terrace-web.service terrace-cms-sweep.timer
for unit in terrace-cms terrace-web; do systemctl is-active --quiet "$unit.service"; done
if [[ $SYNTHETIC == 1 && ! -f $copies/seeded ]]; then
  terrace-environment-seed
  touch "$copies/seeded"
fi
printf '%s from=%s to=%s\n' "$(date -u +%FT%TZ)" "${current:-none}" "$TARGET" >>"$copies/history"
echo "Released $TARGET."
