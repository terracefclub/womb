# Production pair installation

`infra/cloud/rehearsal_pair_install.py` supplies `Operations.install` for the
original and replacement app and relay. The production pair workflow must
already have validated the cohort and armed the independent expiry timer. This
installer uses the normal bootstrap, install and provider boot tools.

Pass a reviewed `rehearsal_lease_driver.Config`, a `Runner` and an
`InstallTarget` for each `(phase, role)`. Use an absolute private run directory
outside the Git checkout. Review the source tree and Linux tool profile as for
the single-host lease. The configuration supplies the staged tree and its
manifest digest, reviewed RAM archive and digest, protected provider credential
reference, and the bounded unit's operator and tool paths. Each target supplies
the exact Nix store JSON install output from `infra/nixos/lease-host.nix` or
`infra/nixos/lease-relay-host.nix`, the reviewed disk capacity in GB, and the
private key staging directory and stored public key from the disposable host's
secrets store. Use four separate host keys. The lease's reviewed cohort inputs
supply the stock bootstrap proofs and corresponding nonces. Prepare the
run-level installed operator SSH key pair separately from the stock root
bootstrap key, and build the system closures with the installed operator's public
key. These artifacts are prepared before opening the lease.

Use `PairInstaller.production_inputs_sha256()` for the plan's
`production_inputs_sha256` and re-read it in preflight and when the transition
gate asks for current production inputs. It binds the checked staged source,
RAM archive digest, approved role outputs, disk capacities and SSH fingerprints.
The archive bytes are verified by the existing stock dispatcher before upload.
The integration's writer cleanup must verify all four exact services returned by
`boot_unit(run, phase, role)` are inactive. Keep the existing expiry timer and
cleanup order. A failed or interrupted install goes to lease cleanup.

The installed operator probe must find the reviewed system running, booted,
and selected at boot, and an ext4 root on the inspected disk. It also checks
for the absence of the role's restored state, confirms the adoption gate is
closed, and reads inactive writers and timers before returning. Hetzner starts
these disposable machines from Debian stock disks. The blank disk proof refers
to the new ext4 installation's empty application state before seeding or restore.
It is anchored to the exact RAM disk and format dispatch receipts. The private
`<phase>-<role>-production-install-proof.json` records their digests and the
installed pin and boot identity.

Run the local fixture from the Womb root.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_install.py -v
```

The fixture uses the existing install-plan recorder on synthetic keys and disk
receipts. It simulates provider, SSH, and Nix-copy outcomes. Live app and relay
boot, storage, and service acceptance still require the approved Linux and
disposable-provider rehearsal.
