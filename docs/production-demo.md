# Demonstrating the full production setup

No standing production exists, deliberately: the club is not ready to run one. This demonstration shows, whenever it is
run, that the whole setup still works: it starts the [production profile](production-profile.md) from nothing on
throwaway virtual machines with made-up people, uses every service, breaks the server, restores it, and removes everything.

## Run

On the x86-64 Linux builder, from a clean checkout, with the website release that `platform/website-release-prod.json` pins:

```sh
BUILD_LOCK=$HOME/.falcon-heavy.lock platform/production-demo WEB_ARCHIVE CMS_ARCHIVE TFC_SOURCE RECEIPT_DIRECTORY
```

A run takes about 95 minutes, half an hour of it steady load. It needs ten processor threads and 60 GB of free disk. Its machines hold
up to 9 GiB of memory. It waits for the build lock (do not hold that lock yourself) and then until the builder has room beside
its other users (`platform/heavy-room`, at most eight hours; never when it would normally still run between 03:15 and 04:45 UTC, which falcon's other project needs). Its server has the full 18 GiB because this run is what proves that
size, so on falcon agree the time with the builder's other project first. It costs nothing on Terrace's builder.
Each run is new, never a cached result. It exits zero only when every step passed and
no process of its machines, which the command watched while they ran, remains. `RECEIPT_DIRECTORY/receipt.json` records the revision, each step with its
duration, the memory and disk measurement, and what remained; it holds no
secret. `run.log` is the machines' build and console log.

The machines, their disks and the server's generated secrets exist only inside the build sandbox, which has no network and
ends with the run, also after a failure or a timeout: Nix ends every process of the build and deletes its directory. The
run's own test keys (certificate authority, operator, escrow and deploy keys) are made for that run alone, open nothing else,
and stay readable in the builder's Nix store until its next garbage collection.

## What a run proves

1. Secrets are generated and encrypted, an empty server boots, and nothing serves before adoption.
2. The website, CMS and accounts are adopted. Documenso, Windmill and Vaultwarden stay closed until their release step
   (`terrace-applications apply`); Windmill also waits for an approved list of accounts.
3. Only SSH and HTTPS answer from another machine.
4. In a real browser, through Terrace sign-in: a document is sent, signed and sealed; a private variable is saved and
   scripts run, including Python 3.12; a password item and its attachment are stored and read back.
5. The server is filled with a few years of made-up data (about 2.7 GB: 1,500 people, 1,500 signed documents, 60,000 finished
   jobs, 400 pictures, 800 vault items and 400 vault files).
6. The server starts with the release of each application before the current one, and a signed update brings the current
   ones. Each changes its database; all earlier data is unchanged and every service passes its browser check.
7. For 30 minutes 40 visitors read every service, a script holding a 400 MB table is always running, one person works in each
   application (in the vault with a pause, because Vaultwarden lets one address sign in ten times and then once a minute) and a backup starts at most seven minutes after the last one ended. Memory and disk stay within the profile's limits.
8. After a rollback the older releases refuse the newer databases and change nothing. The backup from before the update, put
   back on the same server, brings the older releases and their data back.
9. No secret delivered to the server is in a file, in a log or in the arguments of a running process, nor on the raw disk.
   Left out: the database's files, the Nix store, and on the raw disk the sign-in secrets Keycloak keeps in its database.
10. The server and its disk are destroyed. An empty replacement with a new key restores the backup: the checked records are unchanged, everybody signs
   in again, the signed document and the password item open, and Windmill runs a new Python script.

## Size

**Smallest server: 18 GiB of memory and a 40 GiB disk.** `terrace-production adopt` refuses less (it tolerates 8 percent, which the
kernel and the file system take).

| | Measured peak | Required | Why more than the peak |
| --- | --- | --- | --- |
| Memory | 4.2 GiB | 18 GiB | Every service has a ceiling and all ceilings together must leave 25 percent free ([profile](production-profile.md#decisions-waiting-on-the-owner), item 4) |
| Disk | 22.7 GiB: 5.1 GiB first system, 4.5 GiB container images, the rest the second system, data and logs | 40 GiB | Data grows, and each release kept side by side adds about 1.5 GiB and its container images |

The whole demonstration last passed on 2026-12-27 at revision `629a080` (32 steps, 108 minutes with the wait for the builder). It
updated Documenso 2.21.0 to 2.21.1, Windmill 1.914.0 to 1.917.0 and Vaultwarden 1.37.5 to 1.38.0, and went back. Its 30 minutes of
load were 288,530 requests by 40 visitors (none failed, 95 percent answered within 0.12 seconds), 1,185 large scripts (all
succeeded), 69 rounds of a person at work in an application, and four backups. No process was ended for lack of memory and no
service used more than 41 percent of its ceiling. Largest: Keycloak 0.7 GiB, Documenso 0.6 GiB, PostgreSQL and the Windmill worker
0.4 GiB each. The memory peak leaves out file caches, which the system gives up when a program needs the space. The table shows the
highest of the runs of 2026-12-26 and 2026-12-27; the last one used 4.0 GiB of memory and 22.7 GiB of disk, first system included.

So 18 GiB and 40 GiB hold with room to spare. The memory ceilings could be lowered later, after longer use, to fit a 16 GB server.

## What it does not show

- Real mail, payments, DNS, public certificates or members. Mail goes to a local mailbox.
- Many days of use. The provider's network, disk and firewall are only in the runs [on a rented server](#on-a-rented-server).
- Alerts. Monitoring stays off until the club chooses where alerts go.

## On a rented server

The same setup on one real server that exists only for the run: rented, installed over the network, used, checked and
deleted, usually within three hours. **Each run needs its own approval by the owner**, for one disposable CX53 (16 threads, 32 GB of memory,
320 GB disk) in Nuremberg for at most five hours. The list price is about $0.05 an hour, so well under $1. It is the smallest class
above the 18 GiB this setup asserts.

```sh
export BUILD_LOCK=$HOME/.falcon-heavy.lock
# 1. Rents nothing: the plan with a placeholder token, then the same install and steps on a virtual machine of 8 GiB.
platform/production-demo-server check RELEASE_DIRECTORY TFC_SOURCE DEBIAN_IMAGE EVIDENCE_DIRECTORY
# 2. Rents nothing: builds everything and prints the plan, its cost and the exact command of step 3.
platform/production-demo-server plan RELEASE_DIRECTORY TFC_SOURCE TOKEN_FILE ADDRESS servers=1,primary_ips=2,ssh_keys=1
# 3. After the approval, between 03:45 and 16:45 UTC:
platform/production-demo-server run RUN_DIRECTORY PLAN_DIGEST
# Without an approval: delete the plan with its keys and its copy of the token.
platform/production-demo-server discard RUN_DIRECTORY
```

`check` puts its machine 160 ms per round trip away during the steps (`ROUND_TRIP_MS`), as far as Nuremberg was on 2026-12-28:
the signing page ignored the first click there, which never happened nearby. It keeps the server busy for 10 minutes instead of 30 (`LOAD_MINUTES`) and tells the size check that its smaller machine is the declared
size, which only the test's own machine can be told; the demonstration above proves the real size and the load.

`ADDRESS` is the builder's public IPv4 and the last argument of `plan` is what the provider account holds before the run; a
difference stops the run before it rents anything. If Nuremberg has no stock, add `hel1` or `fsn1` to `plan`. If the CX53 is sold out
everywhere, add the location and `cpx62` or `ccx33` (32 GB each, about $0.25 an hour, so under $2): the approval must name that type,
and the plan's digest and the receipt record it. Repeat `check` with the type as its last argument first; its machine then gets a disk of that
type's size, but keeps 8 GiB of memory and 8 threads. `plan` works
only while a run may start, and also prints the system's size and the upload speed that copying it needs.

After the installation (steps 2.1 to 3.5 of the [host steps](cloud-rehearsal.md#host-steps-driver)) the run enrols the made-up
people and opens the applications at their previous releases, uses each in a browser and fills the server. It then takes a backup,
updates to the current releases with a signed deployment, loads the server for 30 minutes, goes back to the previous releases with
the data of that backup, restarts the server and uses everything again. The browsers run on the builder, in a box without network
whose only way out is the SSH connection to the server; the provider's firewall admits SSH from the builder alone.

The [lease driver](cloud-rehearsal.md#production-lease-driver-lease-6) sets the independent deletion timer before it creates anything. It
always deletes the server, address, firewall and key, reads their absence three times and compares the account with the
baseline. `RUN_DIRECTORY/receipt.json` records the steps, the measurement and that comparison. Keys and generated secrets are deleted with it.

### What ran

On 2026-12-28 and 29, on a CPX62 (16 threads, 32 GB of memory, 640 GB disk) in Nuremberg, with synthetic data. **Run 3 passed all 14
steps.** Together the three runs cost about $1.50 before VAT, by the list price.

| Run | Revision | Passed | Why it stopped |
| --- | --- | --- | --- |
| 1 | `f335838` | 7 of 14 | The Documenso signing page, 163 ms per round trip away, ignored the test's first click (run 2 recorded that too). The test now repeats it until it works. |
| 2 | `4e1487f` | 10 of 14 | The builder stalled and the test browser stood still until its time limit. The process list then showed one process outside the run with 10.3 GiB of the 12 GiB that this user may hold. |
| 3 | `7b71fc2` | 14 of 14 | It did not. Its clean-up needed help: see below. |

| Shown on the rented server in run 3 | Result |
| --- | --- |
| Installation | Real UEFI boot, the whole 640 GB disk used, 5.6 GB copied and installed in 14 minutes (about 54 Mbit/s) |
| Sign-in and use | Website and CMS by sign-in and protocol checks; Documenso (a document signed and sealed), Windmill (scripts run) and Vaultwarden in a browser |
| Backup | First backup in 37 seconds, checked in full from its copy off the server |
| Update | Signed; the switch took 42 seconds; all three databases migrated, no checked record changed, every application used again |
| 30 minutes of load | 98,460 requests by 40 visitors, 877 large scripts, 89 rounds of a person at work, four backups; none failed. 95 percent answered within 0.63 seconds. Memory 4.5 GiB, disk 18.2 GiB (22.6 GiB after the way back), no service above 44 percent of its ceiling |
| Way back | The older releases refused the newer databases; the backup from before the update was restored in just under five minutes, with every checked record as before it; every application used again |
| Restart | Answered over SSH after 28 seconds, everything running after 36; every application used again |

Not shown on a rented server: the destroyed server and the disk search for secrets, which only the run on virtual machines covers.
The CX class has never been used here.

**The first clean-up failed after runs 2 and 3.** The server and its address were gone; the firewall and the SSH key, which cost nothing,
were not. After run 3 the cause was plain: Hetzner still listed the deleted server on the firewall, for almost three hours, and
`resume-teardown` ([how](cloud-rehearsal.md)) failed twice. A detach (`remove_from_resources` on the run's own firewall, for that server
alone) cleared it within seconds; the firewall and the key were then deleted by hand and `resume-teardown` finished: the account equalled
its baseline and the timer was off. Run 2 probably had the same cause; there `resume-teardown` finished it six minutes later. That run's
builder also could not verify at first that its SFTP endpoint had stopped.

Since run 3 the clean-up waits and then [detaches the run's own deleted server](cloud-rehearsal.md#a-firewall-that-still-lists-a-deleted-server)
itself; neither has run against Hetzner yet: the [trials of 2026-12-30](cloud-rehearsal.md#a-firewall-that-still-lists-a-deleted-server) did not need them. If a run still ends with exit 3, the reason is in `driver/transcripts/7.3.log` and
`final-detach-*.json` in the run directory; run the printed `resume-teardown`, which tries again. Afterwards
a resume that verifies rewrites `receipt.json` to the verified clean-up (`passed` only if every step of the run had
passed) and keeps what it said before under `teardownHistory`; `driver-resume-*/final-audit.json` holds the passing comparison. A `--delete-after-person-check`
resume compares the inventory once and makes no absence reads: the receipt says so (`verifiedBy`, `absent: false`).

**Without a rental, 2026-12-29:** `check` on trunk `3ef77c4` passed all 14 steps on the virtual machine, 160 ms away with ten minutes of
load. The builds went through `heavy-room` and the memory watch below ran. The detach and the rewritten receipt did not: they need a provider.

**Without a rental, 2026-12-31:** `check` on trunk `f5a0bce` passed all 14 steps again, now with the patched OpenSSL, website `c7c3162`, 60,000 Windmill
jobs from the last seven days and the memory watch during installation. Ten minutes of load: 33,600 requests, 296 large scripts, two backups, none failed.

**Before a run, make sure nothing else on the builder is using this user's memory:** `platform/heavy-room` looks once and cannot keep it free.
The host steps (`check`, `run` and a lease alike) therefore keep looking, before each step and, while they wait on a command,
a browser or a reboot, about every 15 seconds (`infra/nixos/user_memory.py`, reading only). When this user's processes wait
for memory with under 2 GiB left below the limit, or the limit is all but reached, twice in a row, and processes that are not the run's hold 2 GiB or more, the step
fails and names the largest of them: PID, program name and memory, not its arguments. No other process is stopped. A process that launched the run counts like any other. The virtual-machine run also looks
before it starts its guest and keeps looking while it installs, and the lease driver looks before every step up to the
host steps and while one runs, stopping that step's own command (not the bounded writer units, which run outside this
user's limit). `platform/full-rehearsal` and the migration rehearsal watch the same way while their builds run; their
guests run in `system.slice`, so there the watch reads the machine's own free memory and pressure instead.

To see it work in a real shortage without filling anyone's memory:

```sh
python3 -B infra/nixos/user_memory_proof.py
```

It takes 2.9 GiB inside a transient unit limited to 3 GiB. On 2026-12-30 it named the holder before a step after 15 s,
stopped waiting work after 30 s, named a holder that had launched the run, and was quiet afterwards. That shortage was
the limit being reached; the pressure reading and the machine-wide form are covered by
`infra/nixos/test_user_memory.py` only.

In the run of 2026-12-29 the watch raised no alarm. Sampled every 15 seconds while the host steps ran, this user's processes held at most 8.4 of 12 GiB, the
wait for memory (one-minute average) peaked at 4 percent against a threshold of 20, and processes outside the run held 0.3 GiB against 2 GiB. This user's other processes were nearly idle, so
this shows no false alarm in a normal run, not that a real shortage is caught.
