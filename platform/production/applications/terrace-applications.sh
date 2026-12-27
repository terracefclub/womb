# terrace-applications: the explicit release step of Documenso, Windmill and Vaultwarden (root only).
# platform/production/applications.nix prepends the paths and builds it with writeShellApplication.
#
#   terrace-applications apply [documenso|windmill|vaultwarden ...]   migrate, then start; default all
#   terrace-applications restore --snapshot ID documenso|windmill|vaultwarden ...
#                                                                     put back their data from the verified copy of ID, then apply
#   terrace-applications status
#
# Run it after the first adoption, after `terrace-secrets push` changed one of their secrets or the list of
# approved people, and after an update that changed one of their releases. Safe to repeat.
#
# restore is the way back after an update changed a database: first `terrace-production rollback`, then
# `terrace-backup-restore --target TARGET --snapshot ID --dest /var/lib/terrace-restore`. Only the named applications go
# back to that backup. What it replaces stays beside it (database NAME_replaced, directory PATH.replaced). A restore that
# fails puts the present data back; one that was cut off keeps the application closed until it is repeated.
[[ $(id -u) == 0 ]] || { echo 'terrace-applications: run as root' >&2; exit 1; }
usage() { echo 'usage: terrace-applications apply [documenso|windmill|vaultwarden ...] | restore --snapshot ID documenso|windmill|vaultwarden ... | status' >&2; exit 2; }
fail() { echo "terrace-applications: $*" >&2; exit 1; }
start() { systemctl start "$1.service" || fail "$1.service failed; $2 stays closed. The reason: journalctl --namespace='*' -t $1 -n 5; systemctl status $1.service"; }

# The marker opens the service for this release only; any other release's marker is void once its schema may have moved.
close() { rm -f "$state/$1"-* || fail "cannot close $1"; }
stop() { systemctl stop "$@" || fail "could not stop $*"; }
# Each step reports its own failure: bash ignores errexit inside a condition.
open() { install -m 0600 /dev/null "${marker[$1]}" || fail "cannot record the $1 release"; }

declare -A services=(
  [documenso]='terrace-documenso.service terrace-documenso-database.service terrace-documenso-inputs.service'
  [vaultwarden]='terrace-vaultwarden-bootstrap.service vaultwarden.service terrace-vaultwarden-inputs.service'
  [windmill]='podman-terrace-windmill-worker.service podman-terrace-windmill-server.service'
)
stop_services() {
  local units
  read -ra units <<<"${services[$1]}"
  stop "${units[@]}"
}

as_postgres() { (cd / && runuser -u postgres -- "$@"); }
database_exists() { [[ $(as_postgres psql -XAtq -v ON_ERROR_STOP=1 -d postgres -c "SELECT count(*) FROM pg_database WHERE datname = '$1'") == 1 ]]; }
rename_database() { as_postgres psql -Xq -v ON_ERROR_STOP=1 -d postgres -c "ALTER DATABASE $1 RENAME TO $2"; }
dump_of() { echo "$restore/files$dumps/terrace_$1.dump"; }
# From the first change to the last, this file says that the application's data may be half replaced.
unfinished() { echo "$state/restoring-$1"; }
# Everything that can be refused is, before anything stops.
restorable() {
  local path paths copy
  [[ $(tail -n 1 "$restore/reconciliation.txt" 2>/dev/null) == 'RECONCILIATION OK' ]] || fail "$restore holds no verified copy; run terrace-backup-restore first"
  copy=$(sed -n 's/^restored snapshot \([^ ]*\) from target .*/\1/p' "$restore/reconciliation.txt")
  [[ $copy == "$snapshot" ]] || fail "$restore holds snapshot ${copy:-of unknown name}, not $snapshot; remove that directory and run terrace-backup-restore --snapshot $snapshot"
  [[ -s $(dump_of "$1") ]] || fail "the copy has no database of $1"
  read -ra paths <<<"${files[$1]}"
  for path in "${paths[@]}"; do [[ -d $restore/files$path ]] || fail "the copy has no $path"; done
  if [[ -e $(unfinished "$1") ]]; then return; fi
  database_exists "terrace_$1" || fail "the database of $1 does not exist or cannot be read"
  if database_exists "terrace_$1_replaced"; then fail "terrace_$1_replaced is left from an earlier restore; drop it once it is not needed"; fi
  for path in "${paths[@]}"; do
    [[ -d $path ]] || fail "$path does not exist; run terrace-applications apply $1 first"
    [[ ! -e $path.replaced ]] || fail "$path.replaced is left from an earlier restore; remove it once it is not needed"
  done
}
# Puts back whatever a failed or cut-off restore had set aside. Safe to repeat.
put_back() {
  local database=terrace_$1 path paths aside
  aside=$(as_postgres psql -XAtq -v ON_ERROR_STOP=1 -d postgres -c "SELECT count(*) FROM pg_database WHERE datname = '${database}_replaced'") || return 1
  if [[ $aside == 1 ]]; then
    { as_postgres dropdb --if-exists "$database" && rename_database "${database}_replaced" "$database"; } || return 1
  fi
  read -ra paths <<<"${files[$1]}"
  for path in "${paths[@]}"; do
    if [[ -e $path.replaced ]]; then { rm -rf -- "$path" && mv "$path.replaced" "$path"; } || return 1; fi
    rm -rf -- "$path.restoring" || return 1
  done
  rm -f "$(unfinished "$1")"
}
replace_data() {
  local database=terrace_$1 path paths
  read -ra paths <<<"${files[$1]}"
  # The files first, beside the present ones: a full disk shows here, before anything is replaced.
  for path in "${paths[@]}"; do cp -a "$restore/files$path" "$path.restoring" || return 1; done
  # On the disk before anything is renamed: a power failure must not leave an open application with empty files.
  sync || return 1
  rename_database "$database" "${database}_replaced" || return 1
  as_postgres pg_restore --create --exit-on-error -d postgres <"$(dump_of "$1")" || return 1
  for path in "${paths[@]}"; do
    { mv "$path" "$path.replaced" && mv "$path.restoring" "$path"; } || return 1
  done
  sync
}
restore_data() {
  local paths repeat="its data may be half replaced and it stays closed; run the same restore again once the cause is gone"
  close "$1"
  stop_services "$1"
  if [[ -e $(unfinished "$1") ]]; then put_back "$1" || fail "an earlier restore of $1 was cut off and could not be undone: $repeat"; fi
  { install -m 0600 /dev/null "$(unfinished "$1")" && sync "$state"; } || fail "cannot record the restore of $1; its data is unchanged and it is closed; terrace-applications apply $1 opens it again"
  if ! replace_data "$1"; then
    put_back "$1" || fail "the restore of $1 failed and could not be undone: $repeat"
    fail "the restore of $1 failed; its present data is back in place and it is closed; terrace-applications apply $1 opens it again"
  fi
  rm -f "$(unfinished "$1")" || fail "cannot record that the restore of $1 finished: $repeat"
  read -ra paths <<<"${files[$1]}"
  echo "$1: the data of snapshot $snapshot is in place; it replaced terrace_$1_replaced ${paths[*]/%/.replaced}"
}
apply_one() {
  [[ ! -e $(unfinished "$1") ]] || fail "a restore of $1 was cut off, so its data may be half replaced; run that restore again"
  "apply_$1"
}

apply_documenso() {
  close documenso
  stop_services documenso
  start terrace-documenso-migrate documenso
  start terrace-documenso-bootstrap documenso
  open documenso
  start terrace-documenso documenso
}
apply_vaultwarden() {
  close vaultwarden
  stop_services vaultwarden
  start terrace-vaultwarden-migrate vaultwarden
  open vaultwarden
  start vaultwarden vaultwarden
  start terrace-vaultwarden-bootstrap vaultwarden
  [[ -e $ready ]] || fail 'vaultwarden started but did not report ready'
}
apply_windmill() {
  close windmill
  stop_services windmill
  start terrace-windmill-migrate windmill
  if [[ ! -s $subjects ]]; then
    echo 'windmill: migrated, and closed until its sign-in accounts are approved. Each approved person needs a verified Keycloak account; then:' >&2
    echo '  terrace-windmill-bindings propose; terrace-windmill-bindings approve DIGEST; terrace-applications apply windmill' >&2
    return 3
  fi
  open windmill
  start podman-terrace-windmill-server windmill
  start podman-terrace-windmill-worker windmill
}

case ${1:-} in
  apply | restore)
    action=$1
    shift
    snapshot=
    if [[ $action == restore ]]; then
      [[ $# -ge 3 && $1 == --snapshot && $2 =~ ^[0-9a-f]{8,64}$ ]] || usage
      snapshot=$2
      shift 2
    fi
    names=("$@")
    if (( ! ${#names[@]} )); then
      names=(documenso vaultwarden windmill)
    fi
    for name in "${names[@]}"; do [[ -n ${marker[$name]:-} ]] || usage; done
    [[ -z $(printf '%s\n' "${names[@]}" | sort | uniq -d) ]] || usage
    [[ -s $adopted ]] || fail 'this host is not adopted; run terrace-production adopt first'
    # The same lock as terrace-production activate and rollback: never migrate during a switch.
    umask 077
    exec 9>>"$lock"
    flock -n 9 || fail 'a terrace-production activate or rollback, or another apply, is running'
    # The switch outlives a disconnected activate, and its lock. A backup, also one typed by hand, holds the second
    # lock while it runs, so none copies the records of one moment and the database of another.
    exec 8>>"$backup_lock"
    flock -n 8 || fail 'a backup is running; try again when it has finished'
    for unit in terrace-switch terrace-backup terrace-backup-check; do
      case $(systemctl show "$unit.service" -p ActiveState --value) in inactive | failed) ;; *) fail "$unit.service is running; try again when it has finished" ;; esac
    done
    if [[ $action == restore ]]; then for name in "${names[@]}"; do restorable "$name"; done; fi
    # Recomposed from the secrets delivered now. This stops what depends on it: every named service restarts below,
    # and one not named would keep running on inputs that no longer match, so it is started again as it was.
    running=()
    for unit in terrace-documenso podman-terrace-windmill-server podman-terrace-windmill-worker vaultwarden; do
      if systemctl is-active --quiet "$unit.service"; then running+=("$unit.service"); fi
    done
    systemctl restart terrace-application-inputs.service || fail 'the delivered secrets could not be composed; systemctl status terrace-application-inputs.service'
    # Starts this step repeats must not count as a crash loop: systemd refuses the third within minutes.
    systemctl reset-failed terrace-documenso.service podman-terrace-windmill-{server,worker}.service vaultwarden.service 2>/dev/null || true
    result=0
    for name in "${names[@]}"; do
      # In a subshell: one that fails stays closed, and the others still run.
      code=0
      if [[ $action == restore ]]; then ( restore_data "$name" ) || code=1; fi
      if (( ! code )); then ( apply_one "$name" ) || code=$?; fi
      case $code in 0) echo "$name: running" ;; 3) (( result )) || result=3 ;; *) result=1 ;; esac
    done
    if (( ${#running[@]} )); then systemctl start "${running[@]}" || fail 'a service that was running did not start again. If its secrets or the list of people changed, run terrace-applications apply without names; otherwise systemctl --failed'; fi
    exit "$result"
    ;;
  status)
    for name in documenso vaultwarden windmill; do
      if [[ -e ${marker[$name]} ]]; then echo "$name: migrated for this release"; else echo "$name: not migrated for this release; closed until terrace-applications apply $name"; fi
    done
    systemctl show terrace-documenso.service vaultwarden.service podman-terrace-windmill-server.service podman-terrace-windmill-worker.service -p Id -p ActiveState --no-pager
    ;;
  *) usage ;;
esac
