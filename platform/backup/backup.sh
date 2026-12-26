# terrace-backup: encrypted restic backups of database dumps, media and Headscale state.
# Usage: terrace-backup init TARGET | run [TARGET...] | check [TARGET...] | age | retention TARGET [--apply] | metrics | restic TARGET ARGS...

DUMPS=$STATE/dumps
REHEARSAL_MANIFEST=$STATE/rehearsal-files.json
REHEARSAL_PENDING=$STATE/.rehearsal-files.pending

usage() {
  cat >&2 <<'USAGE'
usage: terrace-backup init TARGET        initialise the restic repository (once; never automatic)
       terrace-backup run [TARGET...]    dump databases, hash files, back up, prune
       terrace-backup check [TARGET...]  restic check (metadata plus a data subset)
       terrace-backup age                print backup and verification state; exit 1 if stale, failed or invalid
       terrace-backup retention TARGET [--apply]
                                         preview (default) or apply the retention policy
       terrace-backup metrics            rewrite the Prometheus textfile
       terrace-backup restic TARGET ...  run restic against a configured target
USAGE
  exit 2
}

pick_targets() { # remaining args -> SELECTED
  SELECTED=("$@")
  if [[ ${#SELECTED[@]} -eq 0 ]]; then
    SELECTED=("${TARGETS[@]}")
  fi
}

# ---- staging --------------------------------------------------------------

dump_database() { # name
  local db=$1 out=$DUMPS/postgresql
  DUMP_FILE=$out/$db.dump DUMP_DB=$db as_pg psql -X -q -A -t -F $'\t' -d "$db" \
    -v ON_ERROR_STOP=1 -v rowcounts_file="$out/$db.rowcounts.tsv" <<SQL
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT pg_export_snapshot() AS snap \gset
\setenv TERRACE_PG_SNAPSHOT :snap
\! pg_dump --format=custom --compress=0 --snapshot="\$TERRACE_PG_SNAPSHOT" --file="\$DUMP_FILE" "\$DUMP_DB"
\o /dev/null
SELECT CASE WHEN :SHELL_EXIT_CODE = 0 THEN 1 ELSE 1/0 END;
\o :rowcounts_file
$ROWCOUNT_SQL;
\o
COMMIT;
SQL
  [[ -s $out/$db.dump ]] || die "pg_dump produced no output for $db"
  pg_restore --list <"$out/$db.dump" >/dev/null || die "pg_dump output for $db is unreadable"
  LC_ALL=C sort -o "$out/$db.rowcounts.tsv" "$out/$db.rowcounts.tsv"
  log "dumped database $db ($(wc -l <"$out/$db.rowcounts.tsv") tables)"
}

manifest_fileset() { # name
  local name=$1 root=${FILESET_ROOT[$1]} ex excludes=() fargs=(-type f)
  [[ -d $root ]] || die "file set $name: directory missing: $root"
  IFS='|' read -r -a excludes <<<"${FILESET_EXCLUDES[$name]:-}"
  for ex in "${excludes[@]}"; do
    [[ -z $ex ]] || fargs+=(! -name "$ex")
  done
  (cd "$root" && find . "${fargs[@]}" -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum) >"$DUMPS/manifests/$name.sha256"
  printf '%s\n' "$root" >"$DUMPS/manifests/$name.root"
  log "hashed file set $name ($(wc -l <"$DUMPS/manifests/$name.sha256") files)"
}

snapshot_headscale() {
  local copy=$DUMPS/sqlite/headscale.sqlite
  [[ -f $HEADSCALE_DB ]] || die "Headscale database missing: $HEADSCALE_DB"
  install -d -m 0700 "$DUMPS/sqlite"
  sqlite3 "$HEADSCALE_DB" ".backup '$copy'"
  [[ $(sqlite3 "$copy" 'PRAGMA integrity_check') == ok ]] || die "Headscale database snapshot failed integrity_check"
  sqlite_counts "$copy" >"$DUMPS/sqlite/headscale.rowcounts.tsv"
  log "snapshotted Headscale database"
}

prepare_dumps() {
  rm -rf "$DUMPS"
  # The staging root stays traversable so the PostgreSQL user can reach its own 0700 subdirectory.
  install -d -m 0711 "$DUMPS"
  install -d -m 0700 "$DUMPS/manifests"
  if [[ ${#DATABASES[@]} -gt 0 ]]; then
    install -d -o "$PG_USER" -m 0700 "$DUMPS/postgresql"
    as_pg pg_dumpall --globals-only >"$DUMPS/postgresql/globals.sql"
    as_pg psql -XAt -v ON_ERROR_STOP=1 -d postgres -c "$(python "$BOOTSTRAP_HELPER" query)" \
      | python "$BOOTSTRAP_HELPER" capture "$DUMPS/postgresql/globals.sql" "$DUMPS/postgresql/bootstrap-role.json"
    local db
    for db in "${DATABASES[@]}"; do dump_database "$db"; done
  fi
  if [[ -n $HEADSCALE_ENABLE ]]; then snapshot_headscale; fi
  local fs
  for fs in "${!FILESET_ROOT[@]}"; do manifest_fileset "$fs"; done
  date -u +%FT%TZ >"$DUMPS/created-at"
}

cleanup_dumps() { rm -rf "$DUMPS"; }
cleanup_rehearsal() { cleanup_dumps; rm -f "$REHEARSAL_PENDING"; }

# ---- one target -----------------------------------------------------------

backup_target_inner() { # target; run inside a subshell
  local t=$1 paths=() fs ex excludes=() eargs=() bytes
  select_target "$t" || return 1
  paths+=("$DUMPS")
  for fs in "${!FILESET_ROOT[@]}"; do
    paths+=("${FILESET_ROOT[$fs]}")
    IFS='|' read -r -a excludes <<<"${FILESET_EXCLUDES[$fs]:-}"
    for ex in "${excludes[@]}"; do
      [[ -z $ex ]] || eargs+=(--exclude "${FILESET_ROOT[$fs]}/$ex")
    done
  done
  restic "${ROPTS[@]}" backup --tag terrace --host "$BACKUP_HOST" --quiet "${eargs[@]}" "${paths[@]}" || return 1
  forget_snapshots --prune --quiet || return 1
  if bytes=$(restic "${ROPTS[@]}" stats --mode raw-data --json 2>/dev/null | jq -er .total_size); then
    status_set "$t" repo_bytes "$bytes"
  fi
}

# The one place the retention policy is spelled out; `run` and `retention` both use it.
forget_snapshots() { # extra restic forget arguments
  local within=()
  if (( KEEP_WITHIN_DAYS > 0 )); then within=(--keep-within "${KEEP_WITHIN_DAYS}d"); fi
  restic "${ROPTS[@]}" forget --tag terrace --group-by host,tags "$@" "${within[@]}" \
    --keep-last "$KEEP_LAST" --keep-daily "$KEEP_DAILY" --keep-weekly "$KEEP_WEEKLY" --keep-monthly "$KEEP_MONTHLY"
}

backup_target() { # target
  local t=$1 start end
  start=$(date +%s)
  status_set "$t" backup_last_attempt "$start"
  if (backup_target_inner "$t"); then
    end=$(date +%s)
    status_set "$t" backup_last_success "$end"
    # Start of the grace period for a repository that has never been verified.
    [[ -n $(status_get "$t" backup_first_success) ]] || status_set "$t" backup_first_success "$end"
    status_set "$t" backup_last_ok 1
    status_set "$t" backup_last_duration "$((end - start))"
    log "target $t: backup succeeded in $((end - start))s"
  else
    end=$(date +%s)
    status_set "$t" backup_last_ok 0
    status_set "$t" backup_last_duration "$((end - start))"
    log "target $t: backup FAILED"
    return 1
  fi
}

cmd_run() {
  pick_targets "$@"
  mkdir -p "$STATE/status"
  # Otherwise a dump could show an application halfway through its migration.
  if [[ -n $RELEASE_LOCK ]]; then
    exec 8<"$RELEASE_LOCK"
    flock -w 3600 8 || die "an application release step holds $RELEASE_LOCK"
  fi
  exec 9>"$STATE/lock"
  flock -w 3600 9 || die "another terrace-backup operation holds the lock"
  local failed=0 t
  trap cleanup_dumps EXIT
  local capture=0
  if [[ ${TERRACE_BACKUP_CAPTURE_REHEARSAL:-} == 1 ]]; then capture=1; fi
  if [[ ${TERRACE_BACKUP_CAPTURE_REHEARSAL:-} != "" && $capture == 0 ]]; then
    die "invalid rehearsal manifest opt-in"
  fi
  # The evidence belongs to this opted-in run only. A failed run must not leave old evidence.
  if (( capture )); then
    trap cleanup_rehearsal EXIT
    rm -f "$REHEARSAL_MANIFEST" "$REHEARSAL_PENDING"
  fi
  # Staging runs as a separate process so that `set -e` stays active inside it.
  if ! "$0" _stage; then
    log "staging dumps FAILED; no target was updated"
    for t in "${SELECTED[@]}"; do
      status_set "$t" backup_last_attempt "$(date +%s)"
      status_set "$t" backup_last_ok 0
    done
    write_metrics
    exit 1
  fi
  if (( capture )); then
    local args=(--root "$DUMPS") fs ex excludes=()
    for fs in "${!FILESET_ROOT[@]}"; do
      args+=(--root "${FILESET_ROOT[$fs]}")
      IFS='|' read -r -a excludes <<<"${FILESET_EXCLUDES[$fs]:-}"
      for ex in "${excludes[@]}"; do
        [[ -z $ex ]] || args+=(--exclude "${FILESET_ROOT[$fs]}:$ex")
      done
    done
    python3 "$REHEARSAL_MANIFEST_HELPER" "$REHEARSAL_PENDING" "${args[@]}" || die "rehearsal manifest capture failed"
  fi
  for t in "${SELECTED[@]}"; do
    backup_target "$t" || failed=1
  done
  write_metrics
  if (( capture && !failed )); then
    mv -f "$REHEARSAL_PENDING" "$REHEARSAL_MANIFEST"
  fi
  exit "$failed"
}

cmd_init() {
  [[ $# -eq 1 ]] || usage
  select_target "$1"
  restic "${ROPTS[@]}" init
}

cmd_check() {
  pick_targets "$@"
  exec 9>"$STATE/lock"
  flock -w 3600 9 || die "another terrace-backup operation holds the lock"
  local failed=0 t
  for t in "${SELECTED[@]}"; do
    if (select_target "$t" && restic "${ROPTS[@]}" check --read-data-subset="$CHECK_SUBSET"); then
      status_set "$t" check_last_success "$(date +%s)"
      status_set "$t" check_last_ok 1
      log "target $t: check succeeded"
    else
      # Before the first backup (not initialised, or unreachable) there is nothing to have verified: the unit fails and
      # the backup age already reports the target. Recording it would keep a new host red until the next weekly check.
      if [[ -n $(status_get "$t" backup_last_success) ]]; then status_set "$t" check_last_ok 0; fi
      log "target $t: check FAILED"
      failed=1
    fi
  done
  write_metrics
  exit "$failed"
}

cmd_retention() {
  local t apply=()
  [[ $# -ge 1 ]] || usage
  t=$1
  shift
  if [[ $# -eq 1 && $1 == --apply ]]; then
    apply=(--prune)
  elif [[ $# -ne 0 ]]; then
    usage
  else
    apply=(--dry-run)
  fi
  select_target "$t"
  exec 9>"$STATE/lock"
  flock -w 3600 9 || die "another terrace-backup operation holds the lock"
  forget_snapshots "${apply[@]}"
}

# Verification state of one target; prints a line only when something is wrong.
verification_problem() { # target now max-age
  local t=$1 now=$2 max=$3 checked since
  if [[ $(status_get "$t" check_last_ok) == 0 ]]; then
    echo "target $t: VERIFICATION FAILED (the last repository check did not pass)"
    return 1
  fi
  checked=$(status_get "$t" check_last_success)
  since=${checked:-$(status_get "$t" backup_first_success)}
  [[ -n $since ]] || return 0 # no successful backup yet; reported by the backup age
  if [[ ! $since =~ ^[1-9][0-9]{0,11}$ ]] || ((since > now)); then
    echo "target $t: invalid verification timestamp"
    return 1
  elif ((now - since > max)); then
    echo "target $t: VERIFICATION OVERDUE, none for $((now - since))s (limit ${max}s)"
    return 1
  fi
}

cmd_age() {
  local max=${TERRACE_BACKUP_MAX_AGE:-$MAX_AGE} now t last rc=0
  [[ $max =~ ^(0|[1-9][0-9]{0,11})$ ]] || die "invalid backup age limit"
  local max_check=${TERRACE_BACKUP_MAX_CHECK_AGE:-$MAX_CHECK_AGE}
  [[ $max_check =~ ^(0|[1-9][0-9]{0,11})$ ]] || die "invalid verification age limit"
  now=$(date +%s)
  for t in "${TARGETS[@]}"; do
    last=$(status_get "$t" backup_last_success)
    if [[ -z $last ]]; then
      echo "target $t: no successful backup recorded"
      rc=1
    elif [[ ! $last =~ ^[1-9][0-9]{0,11}$ ]] || (( last > now )); then
      echo "target $t: invalid last success timestamp"
      rc=1
    elif ((now - last > max)); then
      echo "target $t: STALE, last success $((now - last))s ago (limit ${max}s)"
      rc=1
    else
      echo "target $t: ok, last success $((now - last))s ago (limit ${max}s)"
    fi
    if [[ $(status_get "$t" backup_last_ok) == 0 ]]; then
      echo "target $t: LAST RUN FAILED"
      rc=1
    fi
    verification_problem "$t" "$now" "$max_check" || rc=1
  done
  exit "$rc"
}

cmd_restic() {
  [[ $# -ge 1 ]] || usage
  local t=$1
  shift
  select_target "$t"
  exec restic "${ROPTS[@]}" "$@"
}

[[ $# -ge 1 ]] || usage
[[ $(id -u) == 0 ]] || die "run as root"
cmd=$1
shift
case "$cmd" in
  init) cmd_init "$@" ;;
  run) cmd_run "$@" ;;
  check) cmd_check "$@" ;;
  age) cmd_age ;;
  retention) cmd_retention "$@" ;;
  metrics) write_metrics ;;
  _stage) prepare_dumps ;;
  restic) cmd_restic "$@" ;;
  *) usage ;;
esac
