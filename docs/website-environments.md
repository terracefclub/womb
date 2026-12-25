# Website environments: production, staging and pull-request sandboxes

Status, 2026-12-24: built and tested in virtual machines. Nothing here is
deployed, no DNS record exists and no certificate has been requested. The owner asked for production, staging and
per-pull-request test copies of the website, with production on a `prod.`
subdomain instead of the base domain.

## Host names

The domain is `terracefclub.org`, the one this repository already uses. It is
one setting (`terrace.websiteEnvironments.domain`).

| Environment | Website | CMS | Identity |
| --- | --- | --- | --- |
| Production | `prod.terracefclub.org` | `cms.prod.terracefclub.org` | `id.prod.terracefclub.org` |
| Staging | `staging.terracefclub.org` | `cms.staging.terracefclub.org` | `id.staging.terracefclub.org` |
| Pull request N | `pr-N.sandbox.terracefclub.org` | `cms-pr-N.sandbox.terracefclub.org` | `id-pr-N.sandbox.terracefclub.org` |

- Sandbox names sit one level below `sandbox.`, so one wildcard DNS record and
  one wildcard certificate cover every pull request.
- `terracefclub.org`, `www.terracefclub.org` and `princetonterraceclub.org` stay
  exactly where they point today. No environment claims them, and the module
  refuses to. Moving a public name to production is a later launch decision.
- Sandboxes run unmerged code on a sibling name of `prod.`. The website's member
  and editor cookies therefore carry the `__Host-` prefix: the browser never
  sends them to another name and refuses any attempt to set them from one.
  Sign-in cookies of Keycloak on the `id.` names are not sent elsewhere either,
  but Keycloak cannot use the prefix, so a hostile sandbox page could still
  plant junk there and disturb a sign-in. A separate `sandboxDomain` removes
  that too.

## What each environment has

Each environment is one NixOS container built from the existing website, HTTPS
gateway, identity and backup modules. The host only routes TLS connections by
server name to the right container and never decrypts them.

| | Production | Staging | Sandbox |
| --- | --- | --- | --- |
| Website and CMS build | the pinned release, by archive hash | the pinned release, by archive hash | the pull request's CI archives |
| PostgreSQL | own server | own server | own server, deleted with the sandbox |
| Identity | own Keycloak, realm and client secrets | own | own |
| Uploads and invitation outbox | own directories | own | own, deleted with the sandbox |
| Accounts and content | real, once launched | synthetic only | synthetic only |
| Backups | own repository, password and key | own repository, password and key | none |
| Search engines | allowed | `X-Robots-Tag: noindex` | `noindex` |

## Isolation

- Nothing is shared: no database server, realm, secret, upload directory or
  backup repository. Containers cannot open connections to each other or to the
  host.
- A guard compares fingerprints of the secrets of production and staging and
  refuses to start or release them if any value appears twice. Sandboxes create
  random secrets inside their own container.
- Production secrets are created only by an explicit operator command. Staging
  and sandboxes generate their own at first start.
- Staging and sandboxes are seeded from committed synthetic fixtures. There is
  no command that copies production data into them, and none may be added.
- A host that runs sandboxes refuses to run production, except in the VM test
  that proves all three side by side.

## Promotion

1. A pull request's CI run builds the website and CMS archives. The sandbox for
   that pull request runs those archives.
2. After the squash merge, the archives go to staging. The staging pin,
   `platform/website-release.json`, records the archive hashes, the source
   revision and the migration list. `tools/website-promote staging` accepts a
   pull request's archives only when their source tree is one that was merged to
   `dev`; otherwise it needs the archives CI built from `dev`.
3. `tools/website-promote prod` copies staging's pin byte for byte to
   `platform/website-release-prod.json`. The same hashes mean the same Nix store
   path, so nothing is rebuilt between staging and production.

CI keeps archives for seven days. Download them before that and keep them with
their checksums; both pins and any rollback need the files.

Deploying a pin and releasing it are separate steps. `terrace-environment
release NAME` saves the current database, runs the explicit migrations, starts
the applications and checks them.

## Rollback

Run `tools/website-promote rollback REVISION`, deploy, and run
`terrace-environment release prod`. If the newer release had added migrations,
the command refuses, because old code must not run on a newer schema. With
`--restore-database` it puts back the newest saved copy that the older code can
run on and keeps the replaced database under another name. Anything written
since that copy is then only in the replaced database, so the operator has to
ask for it explicitly. Uploads and invitation files are never removed.

## Sandbox lifecycle

- Opening or updating a pull request creates its sandbox. An update starts from
  an empty database, so a sandbox never depends on its own history.
- Closing or merging the pull request ends it. Without a hosted machine, its CI
  job is cancelled together with the job's own machine. With one, the close event
  first cancels a run in progress and then calls `destroy`, which waits for a
  creation that is still running on the host and removes the result. A timer on
  the host also destroys any sandbox that is idle (12 hours), too old (72 hours),
  half-created or unknown, so a missed event cannot leave one running for long.
- There is a hard cap on concurrent sandboxes. Above it, creation is refused;
  nothing is evicted, and CI checks that pull request in its own runner instead.
- Destroying a sandbox removes its container, database, uploads, secrets, route
  and logs, and the command fails if anything is left.

No public hosting exists yet. Until it does, the same host configuration runs
as a bounded virtual machine on a Linux builder or a CI runner, started and
stopped by one command. Setting a target address points the same command at a
real host.

## Commands

On a Linux builder, from this repository (needs `openssl` on the PATH, for
example from `nix shell nixpkgs#openssl`):

```sh
tools/website-sandbox up --hours 8                       # one VM, stops by itself
tools/website-sandbox create 42 WEB.tar.gz CMS.tar.gz TFC_SOURCE
tools/website-sandbox check 42                           # TLS, sign-in, roles, publishing
tools/website-sandbox accounts 42 ~/pr-42-accounts.txt   # synthetic sign-ins, private file
tools/website-sandbox browse                             # tunnel and browser commands
tools/website-sandbox destroy 42
tools/website-sandbox down
```

`tools/website-sandbox ci 42 WEB CMS TFC_SOURCE` does the whole cycle and leaves
nothing. The website's CI runs it for every pull request.

### A hosted sandbox machine

With `TERRACE_SANDBOX_TARGET=root@HOST[:PORT]` the same commands drive a real host
that has `terrace.websiteEnvironments.sandboxes.enable`. There `ci` creates or
updates the sandbox, checks it and leaves it running for reviewers.

- Put CI's public key in `sandboxes.ciKeys`. That key can copy a build in and
  create, check, list and destroy sandboxes. It chooses what a sandbox runs, so
  treat it, and anyone who can change the website's workflow, as root on that
  machine. The module refuses a CI key on a host that carries staging or
  production.
- In the website repository, set the variables `TERRACE_SANDBOX_TARGET` and
  `TERRACE_SANDBOX_KNOWN_HOSTS` (the host's verified key line) and the secret
  `TERRACE_SANDBOX_SSH_KEY`. Without them CI keeps using its own runner.

On an environments host: `terrace-environment status`, `init prod`,
`release NAME [--restore-database]` and `check-secrets`; `terrace-certificates
check` and `renew NAME`; `terrace-sandbox list`, `create`, `check`, `destroy` and
`reap`.

## Certificates

By default the operator puts `cert.pem` and `key.pem` in place by hand. The host can
instead obtain and renew them:

```nix
terrace.websiteEnvironments.certificates = {
  automatic = true;
  acceptTerms = true; # the owner accepts Let's Encrypt's agreement
  contact = "ADDRESS";
  # Only on the sandbox machine, for the wildcard:
  dnsProvider = "NAME"; # a lego provider name
  dnsEnvironmentFile = "/var/lib/terrace-dns.env"; # its API token, root-only
};
```

- Production and staging use http-01, so port 80 opens for the challenge and a
  redirect. The sandbox wildcard needs dns-01.
- Renewal starts with a third of the lifetime left (about 30 days). The new
  certificate is handed to its container, or to every running sandbox, and nginx
  reloads without a restart. A failed order is retried three times a day.
- In both modes `terrace-certificates-check` runs daily and fails when a served
  certificate is untrusted, names the wrong host or has fewer than 14 days left.
  Once `terrace.monitor` is enabled with a destination
  ([monitoring](monitor-host.md)), that failure is an alert. It is off today.

## Adding an environment

```nix
terrace.websiteEnvironments.instances.demo = {
  kind = "staging";
  index = 3;
  release = releases.staging; # platform/website-pinned-releases.nix
};
```

That gives `demo.`, `cms.demo.` and `id.demo.` with their own database, realm
and secrets. Put its certificate in
`/var/lib/terrace-environments/demo/tls/{cert,key}.pem`; a `backup` block adds an
off-site repository.

## Checks

```sh
python3 -B tests/platform/test_website_environments.py
python3 -B tests/platform/test_website_promote.py
nix eval --raw --impure --file platform/website-environments-eval-check.nix
platform/website-environments-check WEB CMS TFC_SOURCE PREVIOUS_WEB PREVIOUS_CMS   # VM, on a builder
platform/website-certificates-check WEB CMS TFC_SOURCE      # VM: issue, renewal, expiry alert
platform/website-sandbox-hosted-check WEB CMS TFC_SOURCE    # hosted lifecycle, a VM as the host
```

## Relation to the production application role

`platform/production/app.nix` is the hardened single-tenant host with sops
secrets, ACME and the deploy and restore drills. It is built from the same
modules and takes its names as options, so it can serve the `prod.` names on a
dedicated machine. The environments module is for a host that carries several
environments. Which one carries production is decided when hosting is bought;
the names are the same in both. `infra/nixos/production-config.nix` builds that
role from `platform/website-release-prod.json`, so `tools/website-promote prod`
moves it too, and it refuses staging's archives until then.
Both pins still share one realm contract (`platform/identity-contract.json`). If a
staging release changes that contract, an older production release no longer
builds (the hashes refuse it) until it is promoted too.
