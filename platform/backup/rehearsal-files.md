# Production rehearsal source manifest

For a promotion rehearsal only, set `TERRACE_BACKUP_CAPTURE_REHEARSAL=1` in the
`terrace-backup` service environment on the rehearsal guest. The ordinary `run`
command then captures the regular-file SHA-256 map for the exact staged dumps
and configured filesets before starting restic. The Headscale `db.sqlite`,
`db.sqlite-wal`, and `db.sqlite-shm` live files use the existing backup
exclusions. The consistent staged `dumps/sqlite/headscale.sqlite` snapshot is
included.

After all selected backup targets complete successfully, the service publishes
`/var/lib/terrace-backup/rehearsal-files.json`, a root-owned mode-0600 JSON
object mapping absolute archived paths to lowercase SHA-256 digests. A failed
run removes the previous receipt and publishes no replacement. The file contains
only paths and hashes. Repository identity, snapshot identity, and escrow
digests are bound separately by the operator.

The opt-in is off by default. The receipt is transient run evidence and should
be copied into the protected rehearsal evidence area before the next scheduled
backup replaces it. Hashing fails closed on unreadable subtrees, links, special
files, overlapping roots, and manifests exceeding 1 MiB minus 512 bytes reserved for snapshot metadata.
An opted-out run leaves any previous rehearsal files alone. A consumer must
bind the receipt to the successful opted-in run while the host is held.

Run the fixture from the Womb root with the development shell active.

```sh
direnv exec . python3 -B platform/backup/test-rehearsal-files.py -v
```

The fixture checks the helper and the backup command's publication logic with
synthetic dumps and simulated targets. Run the [promotion drill](../../docs/restore-promotion.md#5-the-promotion-drill)
to exercise the guest backup service, SFTP and a separate restore reader.
