# Terrace revival

Source audit: 2026-10-27. Owner decisions and provider inventory updated:
2026-10-28. A running existing server is visible in Hetzner Console, but its
OS, applications, data and recovery state have not been verified healthy.

## Agreed scope

- Owner direction updated2026-11-04: complete a functional, repeatable
  bootstrap/recovery/teardown rehearsal on disposable builder VMs, then validate
  a dedicated provider environment. Earlier cost-ceiling questions do not gate
  code or the authorized ephemeral rehearsal. The builder-only work authorizes no
  cloud purchase. Preserve existing server data.
  Update 2026-12-18: the owner authorised a dedicated Terrace Hetzner project
  token on 2026-11-07 (read-only inventory first, existing server outside every
  write target). Disposable, lease-bound provider rehearsals, each needing a
  fresh explicit approval, have run since. Known-full lease 3 (run `90e965da`,
  2026-11-13) proved on Hetzner: host-key pinning, the RAM installer, the install
  plan, FORMAT and install, reboot from the installed disk and networking.
  Lease 4 (run `7d217921`, 2026-11-18) was stopped by builder-lock contention
  before the plan step and proved nothing beyond lease 3. Lease 5 (run `efc9794a`, 2026-11-20, staged at trunk `bb0d526`) passed end to end and was torn down: services launch from installed disks, a backup to a restic repository that was a directory on the build machine, reached through a reverse SSH forward (not a storage provider account, not off-site), retiring the original pair and restore onto a replacement pair, all for the rehearsal profile on synthetic data on private temporary hosts (see [cloud rehearsal](cloud-rehearsal.md#lease-5-result-2026-11-20)); it is one run on one day. It did not exercise the production profile, ACME, the Keycloak administration tool, real data migration, cutover or alerting. [Lease 8](cloud-rehearsal.md#lease-8-result-2026-12-18) installed the app role on one temporary Hetzner host with synthetic data and private TLS. No permanent production host exists and no production provider apply
  has been made (see the [owner runbook](owner-runbook.md) Part 6).
- One x86_64 server on premises later. Hardware, disks, accelerators and network
  are unknown; do not invent a disk layout. Single-node downtime is acceptable.
- Cloud recovery resources stay outside its cluster. No quorum or storage
  replication stretched across the WAN; backups and a CDN do not create HA.
- Keep Documenso, Home Assistant, Frigate, Windmill and Vaultwarden. Windmill is
  the only planned pipeline platform. Prioritize Google Workspace/Drive for
  shared files, with local storage for services and backups.
- Use a dedicated Terrace Hetzner project/account; never provision into the
  personal homelab project. Payload with SvelteKit is the selected CMS/frontend.
- Website: accepting, gritty and countercultural; expressive real media,
  newsletters readable in the page, events, initiatives, donations and Redbubble
  merchandise. Stripe Checkout is selected; receiving account is not connected.
- Community: current members and alumni together, with profiles, stories, groups
  and opt-in mentorship. Keep private member data separate from public publishing.
  Use the Payload/SvelteKit pilot with dedicated Keycloak. Every new account
  requires approval; profile-directory visibility and mentorship are opt-in.
  Moderation ownership remains a prerequisite for real invitations.
- Enable CDN only after origin behavior, authentication and cache exclusions
  pass tests.

## Source inventory

| Project/ref | Evidence | Preserve |
| --- | --- | --- |
| `womb/trunk`, `c946cbf` | NixOS/nginx/Vaultwarden; Python Pulumi; Windmill membership flow | Integrations, schemas, data ownership and credential references |
| `tfc-website/dev`, `9635832` | Django/Wagtail pages, posts, events, menus; TypeScript/webpack | Content models, Terrace assets, Google Calendar sync, menu/document import requirements |
| `tfc-website/prod`, `ce00538` | Older independent branch | History; do not equate it with today's WordPress deployment |
| `wombnet/main`, `0d5b886` | Django/DRF scaffold, Metronic templates, unfinished Constant Contact work | Integration requirements; licensed assets only after review |

WombNet's README says Strapi, but current main is Django. It does not establish
an existing member database or functioning community product.

Womb declares Vaultwarden at `vaultwarden.terracefclub.org`, staging ACME, and
incomplete credential wiring. Old Pulumi declares an Ashburn `cpx11` with a
Debian bootstrap image. Hetzner Console now shows one running Ashburn CPX11 in
the existing Womb project; this does not prove the declared OS, workload,
data, or backup state. Its Nix EFI disk layout must not be carried over without
testing the actual Hetzner boot requirements.

## Service decisions

| Service | Treatment | Remaining evidence/decision |
| --- | --- | --- |
| Website/CMS | Payload + SvelteKit; first hosted workload | Editorial/security spike and complete WordPress inventory |
| PostgreSQL | One instance, separate roles/databases | App compatibility and restore test |
| Identity | Per-user OIDC and roles | CMS adapter; independent emergency access designed and proven in a VM only ([identity administration](identity-admin.md): SSH key and root, no SSO); not exercised on a real host |
| Documenso | Keep, after website platform | Existing endpoint; signing/storage/email requirements |
| Windmill | Keep one bounded worker initially | Preserve membership flow; synthetic tests |
| Home Assistant | Keep on premises | Device inventory and LAN access |
| Frigate | Keep on premises | Cameras, accelerator, storage/retention; no cloud inference |
| Vaultwarden | Keep | Confirm live endpoint, data and backup before migration |
| Human-facing file sharing | Google Workspace/Drive first | Integration identity and existing permissions |
| Community | Payload/SvelteKit with dedicated Keycloak | Approval required; moderation and retention before real invitations |
| Monitoring | Health, certificates, capacity, backup age, external probe | Bounded retention and actionable alerts |
| Backups | Encrypted, off-site, independently recoverable | Credentials, isolated restore and operator recovery |

Omit Ceph, distributed metrics/logging/tracing stacks, data warehouses, extra ETL,
desktop/home-manager modules, gaming/media hobbies, GPU model serving, and a
second node presented as HA. Add components for demonstrated requirements.

## Foundation proposal

Reuse the homelab's operating contracts: pinned dependencies, declarative hosts,
GitOps reconciliation, idempotent bootstrap, individual identity, retained data,
generated-manifest checks, health gates and restore tests. Do not copy personal
inventory, credentials, addresses or replication assumptions.

The small-host candidate is NixOS with single-node K3s, local retained storage,
and a small GitOps controller. K3s reduces control-plane overhead while retaining
Kubernetes deployment contracts. This is a proposal, not measured production
capacity. Its published baseline excludes app resources: [K3s requirements](https://docs.k3s.io/installation/requirements).

Initially run the public site, CMS, database, identity essentials and backups.
Build artifacts elsewhere. Measure memory and load before adding Documenso and
Windmill; the entire wishlist is not promised to fit the temporary VM.

The first application host now has an optional [native website/CMS module](website-host.md)
using the accepted immutable Linux bundles, explicit migrations and existing
PostgreSQL/restic tooling. This keeps the initial recovery path small while
preserving the single-node K3s foundation for later workloads. Its production,
staging and per-pull-request copies are designed in
[website environments](website-environments.md). Neither module
selection enables a deployed host; public activation and combined capacity remain
separate gates.

Checked 2026-10-31: Hetzner lists EU CX43 at $18.49/month excluding IPv4/tax, while
US CPX11 is $20.49 before extras and the CX line is reported unorderable. Public
listings do not prove stock availability. This is historical planning evidence: the November4 direction above supersedes
the earlier US$80 prerequisite. It is not current account pricing, stock or
a provider order. Measure real latency and introduce a CDN after origin checks.
[Provider pricing](https://docs.hetzner.com/general/infrastructure-and-availability/price-adjustment/).

## CMS shortlist

| Platform | Strength | Constraint |
| --- | --- | --- |
| Payload | MIT core, TypeScript, drafts/versions, PostgreSQL | Next.js CMS alongside SvelteKit; turnkey SSO paid, custom strategy needs security tests |
| Wagtail | BSD core, editorial workflow/accessibility, existing Terrace models | Python backend; headless preview integration |
| Ghost | Polished publication/newsletter experience, MIT | MySQL; headless membership limitations; less natural event models |
| Strapi | MIT community core, structured CMS | SSO/history/workflow features gated by paid tiers |
| Directus | Strong data UI | Current MSCL license is not an unrestricted FLOSS choice |
| WordPress | Production content and integrations already exist | Preserve as migration source and rollback until reconciliation passes |

Selected 2026-10-28: Payload with SvelteKit. The comparison above is retained
as decision context. Compare editing an event, illustrated newsletter,
initiative and redirect; preview, roles, export/import and memory. AI assistance
is optional and must not receive private member content by default.

Sources: [Payload license](https://github.com/payloadcms/payload/blob/main/LICENSE.md),
[authentication](https://payloadcms.com/docs/authentication/custom-strategies),
[deployment](https://payloadcms.com/docs/production/deployment),
[Wagtail features](https://wagtail.org/features/),
[accessibility](https://wagtail.org/accessibility/),
[Ghost headless limits](https://ghost.org/docs/jamstack/),
[Strapi plans](https://strapi.io/pricing-cms), [Directus license](https://directus.com/license).

## Earlier community shortlist

The selected implementation is now the custom Payload/SvelteKit pilot above.
This earlier comparison is retained as research context. HumHub matches
profiles, groups and a member directory; review commercial
module dependencies. Discourse best matches searchable stories, moderation,
discussion and chat. Mobilizon centers events/groups. WorkAdventure resembles
a virtual clubhouse, but its Commons Clause license and video infrastructure
make it a poor initial budget/FLOSS fit.

Profiles and mentorship should be opt-in. Decide invitation verification,
membership lifecycle, visibility, moderation ownership, reporting, export and
deletion before collecting personal data. Offer bounded themes/blocks for
creative profiles; never run arbitrary member HTML/JavaScript.

Sources: [HumHub](https://docs.humhub.org/docs/about/humhub),
[Discourse](https://www.discourse.org/features),
[Mobilizon](https://docs.mobilizon.org/about/),
[WorkAdventure license](https://workadventu.re/faq/is-workadventure-open-source/).

See [offline Nix runtime closure inventory](nix-runtime-closure.md) for the read-only closure report and drift procedure.
