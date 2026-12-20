# Production pair writer

The Linux parent constructs `PairWriter(config_path, config_sha256, runner)`
from `infra/cloud/rehearsal_pair_writer.py`. Supply the configuration digest
through the trusted controller from an independent review. The controller
checks that digest before using any configured path. The child reads and
checks the same bytes. Keep the builder account and its provider credential
within the trusted runtime boundary. Keep the independent review signing key
on the reviewer's machine.

Use a canonical run directory named for the approved 32-hex run ID and a
separate canonical sibling directory to hold the writer configuration and
phase signatures. Both directories must be mode 0700, outside Git checkouts.
The configuration and each signature must be mode 0600 and have a single
link. Stage the reviewed source archive separately. The staged source tree
manifest is both `config.manifest_sha256` and `plan.adapter_sha256`. Copy the
staged lease cleanup script to the run directory as required by the expiry
guard. Disable core dumps for the parent before it reads provider credentials.
The bounded writer unit disables core dumps for the child.

The configuration JSON has these exact fields.

| Field | Value |
| --- | --- |
| `schema` | 1 |
| `plan` | The fields of `dataclasses.asdict(rehearsal_production_pair.Plan(...))` |
| `approved_sha256` | The independently approved pair plan digest |
| `credential_sha256` | Digest of the approved provider token bytes after stripping outer whitespace |
| `config` | The driver fields listed below |
| `pulumi_binary` | Absolute reviewed Pulumi executable |
| `approval_public_key` | Independent reviewer's OpenSSH Ed25519 public key |
| `targets` | A mapping for `original-app`, `original-relay`, `replacement-app` and `replacement-relay` |

The driver fields are `run_directory`, `source`, `python`, `credential_file`,
`manifest_sha256`, `sudo`, `unit_path`, `child_path`, `kexec_archive`,
`kexec_sha256`, `ssh`, `ssh_keygen` and `store_dir`. Paths must be absolute.
`unit_path` and `child_path` use colon-separated absolute directories. Each
target contains absolute `outputs`, `host_stage` and `host_public` paths and
the reviewed integer `disk_gb` capacity. Use the real
[installer input digest](production-pair-install.md) for
`plan.production_inputs_sha256`.

For the workflow's preflight, use `writer.preflight_inventory(call)`. It
allows at most 15 seconds for the inventory check and requires the full
baseline identity digest. The applied writer also checks the budget against
its actual systemd start after obtaining inventory and before journaling an
update. Slow provider responses or local verification can still exhaust the
budget. The parent uses `writer.guard` for expiry and local cleanup, and
`writer.installer` for the exact four reviewed host installs. For retirement,
cleanup, and independent inventory, use fresh `writer.transport(deadline,
cancelled)` instances and the locked provider with
`writer.authority(expiry_ready, inventory)`.

For each phase, call `writer.preview(call, phase)`. Foundation and original
share the `create-original` deadline. Replacement uses the
`create-replacement` deadline. The parent must stage each phase input before
its preview. The returned digest identifies the exact private review file.
Review the input, resource targets and saved plan, confirm the review digest
against the protected file, and transfer that digest through the independent
review channel. The reviewer generates the exact signing input with
`approval_message(plan, phase, review_sha256)` and writes those bytes to a
local file named `message`. On the reviewer's machine, sign the file with
OpenSSH.

```sh
ssh-keygen -Y sign -f "$reviewer_key" -n terrace-production-pair-v1 message
```

Deliver only the detached `message.sig` into the configuration sibling
directory as `foundation-approval.sig`, `original-approval.sig` or
`replacement-approval.sig`, with mode 0600. When the applicable signature
arrives within the call deadline, use `writer.apply(call, phase,
observed_review_sha256)`. The parent and child both check the independent
signature, run, phase, plan digest and exact observed preview digest before
the locked provider authorizes the update. Foundation returns its verified
provider IDs and the two host phases return a checked `Cohort`. A failed,
interrupted or ambiguous request goes to the existing teardown and inventory
checks. Keep expiry armed until those checks allow disarm.

Run the offline fixture from the Womb root.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_writer.py -v
```

The fixture exercises actual OpenSSH detached signatures, the locked provider,
the real workflow and its protected receipts through an in-memory provider
and simulated systemd. See the [Linux writer unit test](production-pair-guard.md)
for actual systemd identity checks.
