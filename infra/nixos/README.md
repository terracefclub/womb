# Hetzner system disk profile

`flake.nix` exports `nixosModules.cloud-host`. It composes the pinned Disko
module with Terrace's K3s/SSH host profile and the UEFI/GPT disk layout in
`disk.nix`: a 512 MiB EF00 EFI system partition mounted at `/boot` and an ext4
root partition. Hetzner's current server types boot UEFI: on 2026-11-08 a
disposable CPX22 probe (run `d9840b5d`) failed the former BIOS-only stock
check, so the layout replaces the pinned platform profile's BIOS GRUB with
systemd-boot. `boot.loader.efi.canTouchEfiVariables` is false:
`bootctl` writes no firmware variables and installs the removable fallback
`EFI/BOOT/BOOTX64.EFI`, which a fresh disk boots without an NVRAM entry. BIOS
boot is not supported.
The disk device is **required** and has no default. The build-only test uses
`/dev/vda` in a disposable VM; this says nothing about the future cloud disk.
The flake locks the platform module to Womb commit
`0349a5253018a0d4e8b0c04bdc47da39be77bad5`, so a future platform change
requires a reviewed pin update here.

Before any install, obtain a fresh disposable Terrace-project server, enter
Hetzner Rescue, and record `lsblk -o NAME,SIZE,MODEL,TYPE,SERIAL,PATH` and
`find /dev/disk/by-id -maxdepth 1 -type l`. Confirm the whole system disk,
its size and the server identity. Supply that whole disk to
`terrace.cloudDisk.device`; Disko destroys its contents. Never infer a live
disk from the VM test or an example. Apply only after a matching targeted
Pulumi preview, a project-scope check, and confirmed recovery access.
The module accepts canonical whole `sd`, `vd`, `xvd`, and `nvme` device names,
or a single `/dev/disk/by-id/` name without a `-partN` suffix. This syntax
check cannot prove where a by-id symlink points; verify that in Rescue.

## Production hosts on Hetzner Cloud

`nixosModules.hetzner-production-hardware` is the hardware module a production
host (`production-config.nix`) uses on Hetzner Cloud: `cloud-disk` plus
`hetzner-hardware.nix` (virtio drivers, DHCP). `lease-host.nix` builds the one
leased production app host and its update variants from run inputs, and
`lease_install_plan.py` writes the install plan and installed host key that
`rescue_install.py` checks. See
[cloud rehearsal](../../docs/cloud-rehearsal.md#production-lease-host-prepared-for-lease-6).
`lease_host_steps.py` runs the run sheet's host steps 2.1 to 6 against the installed
host (unit tests: `python3 -B infra/nixos/test_lease_host_steps.py -v`), and
`lease-host-vm-run.sh` runs the whole path in one UEFI guest on the Linux build machine
(`test_lease_host_vm.py`; heavy, not in CI). See
[host steps driver](../../docs/cloud-rehearsal.md#host-steps-driver) and
[VM rehearsal](../../docs/cloud-rehearsal.md#vm-rehearsal-of-the-host-steps).

### Production relay lease manifest

Run the relay-only evaluation on the Linux builder from a clean checkout.
It forces the install derivation and checks the production role, UEFI disk,
SSH, adoption, restored timer holds, manual TLS and SFTP pin without a build.

```sh
direnv exec . nix eval --impure --raw --file infra/nixos/lease-relay-eval-check.nix
```

`lease-relay-host.nix` composes the same production relay and Hetzner hardware
used by `production-config.nix`. It uses `relay.terrace.invalid` and
`nodes.terrace.invalid`. The DERP advertisement uses a documentation IPv4.
The lease needs a private HTTPS path for synthetic clients and an SSH-only
provider ingress policy. This profile supplies neither an external DERP proof
nor a provider action.

Supply a private Nix attrset with `disk` from the verified whole-disk scope,
`operatorKeys`, public `escrowRecipient`, two public `deployKeys`, and the
public `runCa` as a Nix path. Set `backupRepository` to the approved disposable
`sftp:USER@HOST:RUN/relay` repository, `backupPort` to its exact port and
`backupHostKey` to its independently pinned ed25519 public key. Use a relative
path ending in `relay`. The installed leaf certificate, its key, the repository
password and the SFTP private key are delivered through the production secrets
store. `wombRevision` is optional manifest metadata.

To prebuild only the relay install manifest on the Linux builder, use the
shared build lock and a private output path.

```sh
direnv exec . flock "$BUILD_LOCK" nix build --impure --out-link "$RUN/relay-lease" \
  --expr '(import ./infra/nixos/lease-relay-host.nix (import /absolute/private/relay-inputs.nix)).install'
```

That manifest has role `relay` and gives the existing `lease_install_plan.py`
the system, Disko script and installer for that role. A live pair adapter and a
separately approved lease are still required to provision or install it.

## Independent recovery relay

Use the `cloud-disk` export when composing the disk layout with a separately
pinned platform revision. It supplies Disko, GPT, UEFI and ext4 disk settings
without activating services. Import the `hetzner` and `relay` modules from
that same current platform revision and set `terrace.hetzner.enable = true`,
`terrace.hetzner.enableK3s = false` and `terrace.relay.enable = true`.
The relay must remain available independently of the application cluster. The
existing `cloud-host` export retains its original application-host pin and
K3s default. Each role requires its own verified whole disk and explicit
operator public keys.

For a disposable rehearsal, provide a separate private network path and
per-run runtime certificates for the synthetic `.invalid` names. The native
VM test's firewall overrides, Nix-store test key and shared guest paths are
only for the isolated VM driver. See [the relay runbook](../../docs/access-relay.md)
for the operator and service requirements.

Evaluate the three profile compositions from the repository root on the Linux
builder. This checks the boot layout, operator-only SSH, firewall and the
relay's independence without building or touching a disk:

```sh
direnv exec . nix eval --raw --impure --file infra/nixos/profile-check.nix
```

## Application host

For an actual fresh server, compose this module from a **local, uncommitted**
installation flake in Rescue. Its `nixpkgs` input should follow this flake's
locked `nixpkgs`; its NixOS configuration imports
`terrace.nixosModules.cloud-host`, a freshly generated
`hardware-configuration.nix` without filesystem declarations, and a local
module containing at least:

```nix
{
  networking.hostName = "terrace-bootstrap-1";
  networking.useDHCP = true; # verify against this server's network setup
  terrace.cloudDisk.device = "/dev/disk/by-id/REPLACE-WITH-VERIFIED-WHOLE-DISK";
  terrace.hetzner.authorizedKeys = ["ssh-ed25519 REPLACE-WITH-OPERATOR-PUBLIC-KEY"];
}
```

Evaluate the complete NixOS configuration and inspect its `fileSystems`,
`boot.loader.systemd-boot.enable`, SSH settings and firewall before allowing Disko's
destructive `disko` mode. Then use the pinned Disko tooling to partition and
mount the verified disk and `nixos-install --flake` for that same configuration.
Reboot through Hetzner Console, verify operator-key SSH, K3s service and a
single Ready node, and verify port 6443 is unreachable from an external host.
The VM result below checks disk installation and boot; it does not replace
these cloud checks.

The platform profile's GRUB settings remain, but `disk.nix` disables GRUB with
`mkForce`, so no GRUB device is installed.

The install test runs Disko's NixOS installer in an isolated VM, boots the
result under OVMF with read-only firmware variables, so the disk must start
from its fallback path. It checks the ext4 root, the vfat `/boot`, the fallback
loader and `bootctl is-installed`. It disables K3s only
inside that installer test; the separate `platform` VM test covers K3s. Run
only on a Linux builder under the shared heavy-build lock, with distributed
builders disabled:

```sh
: "${BUILD_LOCK:?set the shared build lock path}"
flock "$BUILD_LOCK" nix build .#checks.x86_64-linux.disk-install \
  --no-write-lock-file --max-jobs 1 --cores 2 \
  --option builders ""
```

Verified 2026-10-28 UTC on falcon: Disko's `installTest` passed through the
shared `falcon-heavy` lock (277 seconds including builds; 56 seconds for the
installer/boot VM). The VM installed to a disposable GPT disk, booted under
BIOS/GRUB, reached `multi-user.target`, and mounted an ext4 root. Result:
`/nix/store/x5gwjp50x41n989v4g54wn08lhsw90jq-vm-test-run-disko-terrace-disk-test-disko`.
This does not verify the target Hetzner firmware, disk name or network.
On the same host, Nix evaluation of the disk assertion accepted `/dev/vda`,
`/dev/nvme0n1`, and a whole-disk by-id name, and rejected `/dev/vda1`,
`/dev/nvme0n1p1`, and a by-id `-part1` name. No VM rebuild was needed for
this syntax-only assertion change.

The module is not an install command. It does not supply a disk identity,
network configuration, operator's real public key, or off-host backups.
For recovery, use Hetzner Console/Rescue independently of SSH on the installed
OS; restore the database, token and PVs from tested off-host backups before
switching traffic. Provider image backups alone do not prove database recovery.

### Disposable app and relay pair

Supply the same fresh 32-hex `pairStorageRun` to both lease expressions.
The app installs the pinned website and CMS directly. Previous-release
arguments are invalid in this mode. Each host reaches its own repository on
the independently pinned storage host through a reverse SSH forward on
`127.0.0.1:22433`. The relay also permits a local forward to its loopback
HTTPS listener for the synthetic peer test. The peer policy permits only
the designated test client to reach port 18444 on the private fixture.
Neither synthetic membership nor the additional relay policy is enabled
by ordinary lease builds. Check both expressions on the Linux builder.

```sh
direnv exec . nix eval --impure --raw --file infra/nixos/production-eval-check.nix
direnv exec . nix eval --impure --raw --file infra/nixos/lease-relay-eval-check.nix
```
