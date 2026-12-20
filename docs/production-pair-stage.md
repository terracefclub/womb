# Stage the production pair on Linux

Run `infra/cloud/rehearsal_pair_stage.py` on the approved unprivileged Linux
builder under the shared build queue and a supervised deadline. The adapter
uses the staged Womb platform lock, local Nix realization and private GC
roots. The staging commands make no provider calls.

Prewarm with a disposable Ed25519 host pin before allocating storage. This
does not emit launch settings. Once the separately scoped storage endpoint
has an authenticated host key, materialize both role manifests against that
live pin. Materialization rejects the fixture fingerprint. Both installer
manifests select the distinct storage run's role-specific accounts on the
fixed guest loopback port 22433. The app closure uses the currently pinned
website and CMS archives.

The fresh pair run directory is mode 0700. Place its stock operator key at
`operator-ed25519` and its public half at `operator-ed25519.pub`, both mode
0600. The provider uses that identity only for stock bootstrap. Prewarm
verifies that pair, then creates a separate `host-operator-ed25519` key for
installed app and relay when one has not already been staged. The Nix
closures carry only the installed operator's public key. The four unique
host keys and escrow recipient come from the
[host secrets workflow](production-pair-hosts.md#prepare-host-keys-and-encrypted-stores).

Supply a private mode 0600 input JSON with these exact fields.

| Field | Reviewed value |
| --- | --- |
| `schema` | 1 |
| `source`, `source_sha256`, `revision` | Canonical staged Womb Git archive tree, its driver tree digest, and its 40-hex Womb commit |
| `storage_run` | Separate 32-hex off-site run ID |
| `scratch` | Canonical private Linux tmpfs for host key stages |
| `secrets_inputs`, `secrets_inputs_sha256` | Private host input references and their reviewed file digest |
| `credential_file` | Canonical private provider credential reference for the later controller |
| `run_ca`, `run_ca_sha256` | Public run CA certificate and its digest |
| `web_archive`, `cms_archive`, `tfc_source` | Pinned release archives and the corresponding reviewed TFC source |
| `kexec_archive`, `kexec_sha256` | Approved stock-to-RAM installer archive and its digest |
| `deploy_keys` | Two distinct public Nix deployment keys |
| `app_disk_gb`, `relay_disk_gb` | Reviewed capacities for the app and relay disks |
| `nix`, `sudo` | Absolute resolved Nix executable and the Linux wrapper `/run/wrappers/bin/sudo` |

Each private host-key reference contains only an uncommented `ssh-ed25519`
public line and terminating newline. Pass the independently checked SHA-256
of the file. Normalize the authenticated live storage pin without its
original host column.

```sh
direnv exec . flock "$BUILD_LOCK" python3 -B infra/cloud/rehearsal_pair_stage.py \
  prewarm "$pair_run_directory" --inputs "$pair_stage_inputs" \
  --approved-input-sha "$pair_stage_inputs_sha" --host-key "$pair_fixture_public_key" \
  --approved-host-key-sha "$pair_fixture_public_key_sha"

direnv exec . flock "$BUILD_LOCK" python3 -B infra/cloud/rehearsal_pair_stage.py \
  materialize "$pair_run_directory" --inputs "$pair_stage_inputs" \
  --approved-input-sha "$pair_stage_inputs_sha" --host-key "$pair_live_storage_public_key" \
  --approved-host-key-sha "$pair_live_storage_public_key_sha"
```

The private `production-pair-stage-materialized.json` receipt contains
the exact writer `config` and four `targets`, rooted `tools`, the sealed
secret stage digest and the creator and production input digests. Review
these for the separate pair plan. Both phases of a given role share the
reviewed closure and use their own stage directories and host pins.
Preserve the store roots until the run and independent cleanup complete.
An interrupted stage preserves the private receipts and known stage paths
for reconciliation.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_stage.py -v
```

The offline fixture exercises the real production install input verifier
with a synthetic Nix store and a fake build command. When available, the
Nix parser checks all three generated expressions without building.
