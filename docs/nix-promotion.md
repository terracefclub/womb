# Promote a service from the official artifact to the Nix build

`terrace-promote` moves one service on a running host: Vaultwarden, Documenso or
Windmill. It takes a snapshot first, checks the result and puts the official
service and its data back if anything is wrong. The
[migration rehearsal](nix-migration-rehearsal.md) proves the artifacts. This
command applies that move to a host that people use.

It has only run on virtual machines with synthetic data. No Terrace production
server exists yet. The official artifacts stand in for the services hosted
elsewhere today. The command is for the periodic demonstrations and for a future
cutover on a host that runs those artifacts from these modules.

## What must be true of the host first

The command works on a host that runs the modules in this repository:
`terrace.windmill`, `terrace.documenso` or `terrace.vaultwarden`, with
`terrace.identity`, an enabled `terrace.backup` target and
`terrace.promotion.enable = true`. Enabling the last one installs the command and
its gates. It restarts the three services and nginx once and changes no artifact.

On any other host the command refuses, because the system has no promotion
manifest. A host that is installed with the Nix builds from the start needs no
promotion.

Two inputs stay outside Git:

- **A test account.** An ordinary Keycloak account with a password and no second
  step, approved in all three services and a member of one Documenso team. Put
  `{"username": ..., "password": ..., "email": ...}` in
  `/var/lib/terrace-promotion-inputs/account.json`, owned by root with mode 0400.
- **The evidence file.** Written on the build machine by
  `tools/nix-promotion-evidence` from the completed cloud rehearsal and fresh
  release gate results.

## Systems

Build three systems, each with one more service changed:

| Step | Setting added to the previous system |
| --- | --- |
| 1. Vaultwarden | `terrace.vaultwarden.release` back at its default, which has the source-built web vault |
| 2. Documenso | `terrace.documenso.runtime = "source"` |
| 3. Windmill | `terrace.windmill.sourceBuild.enable = true` |

Windmill goes last because its database cannot go back without the snapshot. Copy
each system to the host with the deploy path. Do not activate it. The command does.

`terrace-production activate` is not used for this: it switches a whole system and
does not restore a service's data.

## Evidence

On the build machine, with the run directory of the completed cloud rehearsal:

```sh
tools/source-image-scan-ci documenso "$scans/documenso" >documenso-gate.json
tools/source-image-scan-ci windmill "$scans/windmill" >windmill-gate.json
tools/service-scan-ci "$scans/services" vaultwarden webvault
tools/nix-promotion-evidence --rehearsal "$run" \
  --documenso-gate documenso-gate.json --windmill-gate windmill-gate.json \
  --service-scan "$scans/services/report/services.json" --output evidence.json
```

A rehearsal records the artifacts it used. One from before that change recorded
none, so name its revision with `--rehearsed-checkout DIR`, a clean checkout. The
artifacts are then rebuilt from it.

If the artifacts change after the rehearsal, for example with a security update,
the command refuses them. Rehearse again.

## Commands

```sh
terrace-promote vaultwarden --system SYSTEM --evidence evidence.json --dry-run
terrace-promote vaultwarden --system SYSTEM --evidence evidence.json
terrace-promote bindings --system SYSTEM      # Windmill only, before its dry run
terrace-promote windmill --system SYSTEM --evidence evidence.json --bindings SHA256
terrace-promote status
terrace-promote abort
terrace-promote recover
```

| Exit | Meaning |
| --- | --- |
| 0 | Promoted, or the dry run passed |
| 1 | Refused before any change, or rolled back. The official service runs |
| 2 | Not finished. The service is closed, unless the message says that only tidying up is left. Run `terrace-promote recover` |
| 3 | An earlier interrupted attempt is settled. Nothing new was started |
| 4 | You stopped watching. The promotion continues |

The work runs in its own systemd unit, so a dropped connection does not stop it.

## What it checks first

All of these only read. Any refusal stops the command.

| Check | Refuses when |
| --- | --- |
| Nothing else is running | a backup, deployment or earlier attempt is active or unfinished |
| System | the running system is not the boot default, or the new one is for another host, has another kernel, or changes anything else in `/etc`, a unit of another service, users, or the gateway of another site. New commands in the system path are not compared |
| Service | the official service is not running, or its data directory is a link or a mount |
| Artifact | its path or content hash is not the one in the evidence, or that rehearsal did not finish against a cloud host |
| Release gate | the result failed, is older than 7 days, or judged another image file. For Vaultwarden, evidence is written only if both the server (`vaultwarden`) and the static web vault (`webvault`) passed, and the web vault verdict is for the rehearsed store path. The command also refuses, at any age, evidence without a web vault verdict or with one for another store path than the one being promoted. The server does not change in a promotion, and the host cannot match its scan to its own server |
| Backup | `terrace-backup age` is not clean, or no verification has passed |
| Disk space | less than the copies need plus 5 GiB |
| Sign-in | the test account file, identity provider or a certificate is not usable, or a certificate expires within 7 days |
| Alerts | one monitoring cycle, with no memory and no delivery, would report anything |
| Windmill | a stored Python 3.13 version, a script, flow or app locked to it, or sign-in bindings that nobody reviewed. Jobs due while it would be closed are shown as a note |

## What it does

1. Signs in on the official service and writes one test record. If this fails,
   nothing starts.
2. Loads the new image while the old service answers.
3. Pauses the regular backups. Closes the service: nginx answers 503 to everyone
   but this command, including other programs on the host. A second gate stops the
   units from starting, until the command starts them itself. Both survive a reboot.
   For Windmill it first waits up to 10 minutes, still open, until no job runs.
   Once closed it waits up to one more minute and holds every queued job, so no
   further queued job can start before the worker stops. When the server and worker
   are down it holds what was added in between.
4. Takes an encrypted off-site snapshot, tags it `rollback-hold`, restores it
   next to the live data, requires `RECONCILIATION OK` and a time after the
   closing. A rollback uses the restored copy, so it needs no network, unless a
   power loss damaged the copy. Then it fetches the snapshot again.
5. Switches with `switch-to-configuration test`. The official system stays the
   boot default.
6. Runs the service's own migration units, and for Windmill approves the reviewed
   bindings. This ends sessions of people without an earlier binding.
7. Compares stored data with digests taken before the snapshot, using the
   [rehearsal's list](../platform/nix-migration/retained.py). Checks which program
   runs, signs in through Keycloak, writes and reads one test record, runs
   `terrace.promotion.extraChecks`, and asks monitoring again.
8. Makes the new system the boot default, opens the service, releases held
   Windmill jobs, deletes the restored copy and writes a receipt in `/var/lib/terrace-promotion/receipts/`.

The test record is a folder in Documenso and Vaultwarden, deleted again, and a
worker job in Windmill, which stays in its history.

Monitoring reports the closed service while it is closed. Expect that alert.

## Rollback

A failed check, `terrace-promote abort`, or 60 minutes after closing
(`terrace.promotion.deadlineMinutes`) starts it:

1. Close and stop the service. The official system starts at boot again.
2. Rename the current database, restore the snapshot's, and replace the state
   directories. Compare the digests again.
3. Switch back to the official system.
4. For Windmill, remove the binding approval and run
   `terrace-windmill-end-sessions`. The snapshot holds sessions that were ended
   later, and none may come back. Everyone signs in again, and personal API tokens
   must be made again.
5. Start the official service, repeat the checks, and only then open it. An alert
   about something else, such as the backup that failed, is shown and recorded and
   does not keep the service closed.

The service was closed from before the snapshot, so nothing a person wrote is lost.

### What the services delete by themselves

Windmill deletes finished jobs by age about every ten seconds, also before the
comparison in step 7. So that comparison leaves out jobs that could reach the limit
before `deadlineMinutes` passes. The limit is the shorter of the current one and the
new system's `terrace.windmill.jobRetentionDays`. If the new one is shorter, the dry
run says how many finished jobs the move deletes. A newer job that is missing or
changed still sends the service back. After a rollback every job is compared, also
the expiring ones, because Windmill has not touched the restored database. Variables
with an end date are treated the same way.

A loss among the jobs that are left out is therefore not noticed during a promotion.
The dry run says how many there are.
Documenso and Vaultwarden delete nothing that is compared: Documenso's own cleanup
removes sign-in handoffs and rate limits, and Vaultwarden's trash is never emptied by itself here.
Documenso can seal a document that was fully signed but not yet sealed at the
closing. Its sweep first looks 30 seconds after the server starts, normally after
the comparison. If it is earlier, that counts as changed data and the service goes back.

### Windmill jobs

A job that was queued at the closing runs once, whether the promotion succeeds or
rolls back. Before the snapshot, every row of Windmill's queue (`v2_job_queue`)
gets the prefix `terrace-held:` on its tag, and once more after the server and
worker have stopped, for jobs added meanwhile. A worker only takes a job whose tag it
serves, also when a waiting approval or sleep times out, so the new build cannot
run these jobs, and the snapshot holds them in the same state. The tags come back
only after the outcome is final: on the new database after a success, on the
restored one after a rollback. The receipt counts them as `heldJobs`. A job that
became due meanwhile runs late. A schedule keeps its queued occurrence, so
Windmill does not queue a second one.

This does not cover:

- **Jobs that the new build creates while closed.** The test job runs, and so does
  anything the new server creates itself: its own upkeep, and triggers that listen to an outside
  source (websocket, database or message queue). After a rollback the database no
  longer knows about those runs, but what they did outside stays done, and an
  outside source may deliver the same event again. Turn such triggers off first.
  Public webhooks and the schedule or run buttons are unreachable while closed.
- **A job that is cut off.** A job that the official server adds after the first
  hold, and that the worker takes before it stops, is cut off, and Windmill runs it
  again, as after any restart of the official worker.
- **A backup restored by hand** that carries held tags: the held snapshot of a
  promotion (below), or a regular backup taken while a rollback was `NOT FINISHED`,
  because regular backups resume then although the jobs stay held. Its jobs are
  still held, and they may have run since. Check each before you release it with
  `UPDATE v2_job_queue SET tag = substr(tag, 14) WHERE tag LIKE 'terrace-held:%'`,
  or cancel it.

An interrupted run leaves a journal. The same command, or `recover`, reads it and
rolls back, unless every check had already passed. Then it finishes. Each rollback
step can repeat. If the rollback itself fails, the service stays closed, the
snapshot stays off-site and `recover` tries again. After a kill the regular backups
of the whole host stay paused until `recover` or a restart, so do not leave it.

After a success there is no automatic way back, because people write new data. To
return later, restore the held snapshot by hand as the rehearsal does, and accept
the loss of newer Windmill data. The receipt names the snapshot. When you no
longer need it:

```sh
terrace-backup restic TARGET tag --remove rollback-hold SNAPSHOT_ID
```

## What only production can show

| Not proven | How the command detects or bounds it |
| --- | --- |
| Time with the real amount of data | Shows how long the last backup took. The limit ends in a rollback. The rollback's own steps have separate, longer limits |
| Disk use with real data | Computed from the real database and file sizes before it starts |
| Windmill's migration on real scripts and history | Stored people, scripts, secrets and job results are compared. A failure restores the snapshot. Whether each real workflow still gives the right result needs a person |
| Real people's sessions | Documenso and Vaultwarden sessions are not touched. Windmill's end, by design. Only the test account's sign-in is checked |
| Two-step sign-in, passkeys and real email | Not checked. The test account has no second step |
| Public DNS and the network path | Checks go through the host's own nginx with the public name and certificate. Public DNS is shown as a note, not judged. Open each site from outside afterwards |
| Real certificates | Verified and required to last 7 more days |
| The boot loader | The new boot entry is written, but the virtual machine has none to install, so no test has rebooted into a promoted system |
| Memory and speed under real load | Not checked. Watch the host for the first day |
| Alerts reaching a person | No destination is chosen yet. The command asks the monitoring rules and delivers nothing |

## Test

```sh
BUILD_LOCK=/absolute/lock CHECK_TIMEOUT=14400 CHECK_BUILD_TIMEOUT=14400 \
  platform/nix-promotion-check TFC_SOURCE
python3 -B tests/platform/test_nix_promotion.py
```

`platform/nix-promotion-check` needs the Linux builder with KVM. It starts the
official services on one guest and a backup target on another. Then, for each
service, it interrupts a promotion, forces a failure after the new build has
stored data, checks that this data is gone, and promotes. It loses the whole
machine without warning in the Vaultwarden interruption, kills the command in the
other two, and uses `abort` once. It also makes the backup fail after closing, and
makes a rollback fail once before `recover` finishes it. It keeps a job running
while Windmill waits to close, and a job that is due while Windmill is closed must
run once across a rollback; it reports each run to a program that no database
restore reaches. A forced Windmill failure is repeated after an attempt that failed
for another reason. It hangs
the switch until a 5 minute limit passes, fails Windmill's migration after it
changed the database, and damages the restored copy before a rollback. For
Windmill it also moves from 30 days of finished jobs to 7 with older jobs stored:
the promotion succeeds after they are deleted, and goes back when a newer one is lost.
