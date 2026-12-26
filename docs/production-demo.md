# Demonstrating the full production setup

No standing production exists, deliberately: the club is not ready to run one. This demonstration shows, whenever it is
run, that the whole setup still works: it starts the [production profile](production-profile.md) from nothing on
throwaway virtual machines with made-up people, uses every service, breaks the server, restores it, and removes everything.

## Run

On the x86-64 Linux builder, from a clean checkout, with the website release that `platform/website-release-prod.json` pins:

```sh
BUILD_LOCK=$HOME/.falcon-heavy.lock platform/production-demo WEB_ARCHIVE CMS_ARCHIVE TFC_SOURCE RECEIPT_DIRECTORY
```

A run takes about 40 minutes. It needs 16 GiB of available memory (it refuses to start with less; it used about 11), ten processor threads and 60 GB of free disk while
it runs. On falcon all Nix builds together may use 23 GiB, so run it when no other large build runs. It costs nothing on Terrace's
builder. Each run is new, never a cached result. It exits zero only when every step passed and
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
| Memory | 2.6 GiB | 18 GiB | Every service has a ceiling and all ceilings together must leave 25 percent free ([profile](production-profile.md#decisions-waiting-on-the-owner), item 4) |
| Disk | 6.5 GiB: 3.7 GiB system, 2.8 GiB data and container images | 40 GiB | Room for several releases side by side and for data to grow |

The whole demonstration passed on 2026-12-26 in 40 minutes (29 steps). Measured in that run and earlier
ones that day (the larger value is given), over four minutes each: 20 visitors read every service (about 20,000 requests, none failed, 95 percent
answered within 0.09 seconds) while one person at a time used each application and a backup ran. No process was
ended for lack of memory. Largest: Keycloak 0.7 GiB, Documenso 0.5 GiB, PostgreSQL 0.3 GiB. The data was tiny and nobody ran a heavy
Windmill script, so real use needs more than this peak. The gap also means that the ceilings could be lowered later, after
longer use, to fit a 16 GB server.

## What it does not show

- Real mail, payments, DNS, public certificates or members. Mail goes to a local mailbox.
- A real provider's network, disks or firewall, or many days of use.
- Alerts. Monitoring stays off until the club chooses where alerts go.

## On a rented server

Not run. It needs one new disposable lease, approved separately by the owner. `infra/nixos/lease-host.nix` takes
`applications = true`, which adds the three applications and the 18 GiB size to the lease host, and
`infra/nixos/production-eval-check.nix` checks that variant.

Two things are missing before a lease can run it: the lease driver (`infra/cloud/rehearsal_lease_driver.py`) creates a
CPX42 with 16 GB, which the size check refuses, and it has no steps for the applications or their browser checks. The
smallest class that fits has 32 GB, for example CX53 at $34.99 a month in the
[list prices recorded here](access-relay.md), about $0.05 an hour, so under $1 for a six-hour lease with its address.
Check price and stock again on the day.
