# Prepare private pair rehearsal inputs

Run the input preparation on the Linux controller before acquiring either
provider lease. It creates only local synthetic keys, certificates,
references and run directories. Prewarm the reviewed closures separately
using the resulting stage spec and fixture SSH pin.

Create a canonical owner-only mode 0700 root outside Git. Place
`app.password` and `relay.password` in that root as separate mode 0600
single-link files. Each file contains exactly 64 lowercase hexadecimal ASCII
characters and one trailing newline. Generate the two values independently
on the approved controller and deliver the same role value to the independent
reader through its protected channel. Keep the app and relay reader SSH
private keys on that independent machine.

Supply a reviewed mode 0600 JSON object with these exact fields.

| Fields | Input |
| --- | --- |
| `source`, `source_sha256`, `revision` | Canonical staged Womb archive, its source tree digest and 40-hex commit |
| `scratch` | Private canonical Linux tmpfs used by the encrypted host staging tool |
| `credential_file` | Canonical provider credential reference, which may be supplied later |
| `web_archive`, `cms_archive`, `tfc_source` | Verified release archive paths and source directory |
| `kexec_archive`, `kexec_sha256` | Reviewed RAM installer archive and digest |
| `app_disk_gb`, `relay_disk_gb` | Reviewed integer limits for each host role |
| `nix`, `sudo`, `storage_run` | Canonical Nix executable, `/run/wrappers/bin/sudo`, and a fresh distinct 32-hex storage run ID |

Use the reviewed Linux OpenSSL and OpenSSH binaries. The paths named for
the pair and storage run IDs must be absent before preparation.

```sh
direnv exec . python3 -B infra/cloud/rehearsal_pair_inputs.py \
  --root "$private_root" --pair-run "$pair_run" \
  --specs "$reviewed_specs" --specs-sha256 "$reviewed_specs_sha256" \
  --openssl "$reviewed_openssl" --ssh-keygen "$reviewed_ssh_keygen"
```

The protected `production-pair-inputs-prepared.json` in that root records
both run directories, the stage spec and its digest, the generated run CA
and its digest, the fixture storage pin and its digest, the storage nonce
digest and the per-role writer and password paths. The pair stock and
installed SSH keys, separate storage stock key, and both role writer keys
are distinct. The app leaf contains the three approved website, CMS and
identity names. The relay leaf contains only the synthetic relay hostname.
Both leaves are signed by the same short-lived private CA. Preparation
removes its temporary signing key and fixture private key after local use.
The Nix deploy stage receives only the two public signing keys. The leaf
private keys, deploy private keys and Restic credentials remain in the
protected workspace.

Pass the receipt's stage spec and approved digest to the Linux stage
command. Run prewarm with the fixture host pin and its approved digest.
Then use the Bun executable from the reviewed prewarm tool root to stage
the separate storage creator from the same exact source.

```sh
direnv exec . python3 -B infra/cloud/rehearsal_pair_inputs.py \
  --root "$private_root" --stage-storage \
  --prepared-sha256 "$approved_prepared_receipt_sha256" --bun "$reviewed_bun"
```

Storage creator staging uses the existing frozen dependency installation
with package scripts disabled. Prepare its dependency cache as needed
before the authorized launch window. The actual acquired storage host key
still has to be observed and independently approved before the pair stage
is materialized.

Run the offline fixture from the combined Womb checkout.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_inputs.py -v
```

The fixture creates real local TLS certificates, SSH keys and Nix signing
keys under a temporary private root. It simulates Bun staging and verifies
that changed source, reused passwords and changed receipt digests fail
closed.
