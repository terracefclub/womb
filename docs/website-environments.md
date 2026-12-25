# Website environments: production, staging and pull-request sandboxes

Status: design, 2026-12-24. Nothing here is deployed, no DNS record exists and
no certificate has been requested. The owner asked for production, staging and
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
- Sandboxes run unmerged code. A page on any `*.terracefclub.org` name can set
  cookies for the whole domain, which could disturb a sign-in on `prod.`. The
  sandbox domain is therefore its own setting (`sandboxDomain`). Before
  sandboxes are reachable by the public, move it to a separate domain or give
  the website's session cookies the `__Host-` prefix.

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
- A guard compares fingerprints of every secret across environments and refuses
  to start them if any value appears twice.
- Production secrets are created only by an explicit operator command. Staging
  and sandboxes generate their own at first start.
- Staging and sandboxes are seeded from committed synthetic fixtures. There is
  no command that copies production data into them, and none may be added.
- A host that runs sandboxes refuses to run production, except in the VM test
  that proves all three side by side.

## Promotion

1. A pull request's CI run builds the website and CMS archives. The sandbox for
   that pull request runs those archives.
2. After the squash merge, the archives go to staging. A pin file records the
   archive hashes, the source revision and the migration list. The promotion
   tool accepts a pull request's archives only when their source tree is
   identical to the merged `dev` tree; otherwise it needs the archives CI built
   from `dev`.
3. Production takes staging's pin byte for byte. The same hashes mean the same
   Nix store path, so nothing is rebuilt between staging and production.

Deploying a pin and releasing it are separate steps. `terrace-environment
release NAME` saves the current database, runs the explicit migrations, starts
the applications and checks them.

## Rollback

Point the pin back at the previous release, deploy, and run
`terrace-environment release NAME`. If the newer release had added migrations,
the command refuses, because old code must not run on a newer schema. With
`--restore-database` it puts back the copy saved before the promotion and keeps
the replaced database under another name. Anything written since the promotion
is then only in that kept copy, so the operator has to ask for it explicitly.

## Sandbox lifecycle

- Opening or updating a pull request creates its sandbox. An update starts from
  an empty database, so a sandbox never depends on its own history.
- Closing or merging the pull request destroys it. A timer on the host also
  destroys any sandbox that is idle, too old, half-created or unknown, so a
  missed event cannot leave one running.
- There is a hard cap on concurrent sandboxes. Above it, creation is refused;
  nothing is evicted.
- Destroying a sandbox removes its container, database, uploads, secrets, route
  and logs, and the command fails if anything is left.

No public hosting exists yet. Until it does, the same host configuration runs
as a bounded virtual machine on a Linux builder or a CI runner, started and
stopped by one command. Setting a target address points the same command at a
real host.

## Relation to the production application role

`platform/production/app.nix` is the hardened single-tenant host with sops
secrets, ACME and the deploy and restore drills. It is built from the same
modules and takes its names as options, so it can serve the `prod.` names on a
dedicated machine. The environments module is for a host that carries several
environments. Which one carries production is decided when hosting is bought;
the names, release pins and data layout are the same in both.
