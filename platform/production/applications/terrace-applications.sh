# terrace-applications: the explicit release step of Documenso, Windmill and Vaultwarden (root only).
# platform/production/applications.nix prepends the paths and builds it with writeShellApplication.
#
#   terrace-applications apply [documenso|windmill|vaultwarden ...]   migrate, then start; default all
#   terrace-applications status
#
# Run it after the first adoption, after `terrace-secrets push` changed one of their secrets or the list of
# approved people, and after an update that changed one of their releases. Safe to repeat.
[[ $(id -u) == 0 ]] || { echo 'terrace-applications: run as root' >&2; exit 1; }
usage() { echo 'usage: terrace-applications apply [documenso|windmill|vaultwarden ...] | status' >&2; exit 2; }
fail() { echo "terrace-applications: $*" >&2; exit 1; }
start() { systemctl start "$1.service" || fail "$1.service failed; $2 stays closed. The reason: journalctl --namespace='*' -t $1 -n 5; systemctl status $1.service"; }

# The marker opens the service for this release only; any other release's marker is void once its schema may have moved.
close() { rm -f "$state/$1"-* || fail "cannot close $1"; }
stop() { systemctl stop "$@" || fail "could not stop $*"; }
# Each step reports its own failure: bash ignores errexit inside a condition.
open() { install -m 0600 /dev/null "${marker[$1]}" || fail "cannot record the $1 release"; }

apply_documenso() {
  close documenso
  stop terrace-documenso.service terrace-documenso-database.service terrace-documenso-inputs.service
  start terrace-documenso-migrate documenso
  start terrace-documenso-bootstrap documenso
  open documenso
  start terrace-documenso documenso
}
apply_vaultwarden() {
  close vaultwarden
  stop terrace-vaultwarden-bootstrap.service vaultwarden.service terrace-vaultwarden-inputs.service
  start terrace-vaultwarden-migrate vaultwarden
  open vaultwarden
  start vaultwarden vaultwarden
  start terrace-vaultwarden-bootstrap vaultwarden
  [[ -e $ready ]] || fail 'vaultwarden started but did not report ready'
}
apply_windmill() {
  close windmill
  stop podman-terrace-windmill-worker.service podman-terrace-windmill-server.service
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
  apply)
    shift
    names=("$@")
    (( ${#names[@]} )) || names=(documenso vaultwarden windmill)
    for name in "${names[@]}"; do [[ -n ${marker[$name]:-} ]] || usage; done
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
      ( "apply_$name" ) || code=$?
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
