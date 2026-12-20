# Stock Debian SFTP proof for the production pair

The native fixture boots a disposable copy-on-write overlay from the same
pinned Debian image as the [stock installer test](cloud-rescue-install.md#the-offline-stock-to-ram-proof).
The guest runs with QEMU networking restricted and one loopback SSH forward.
Its NoCloud bootstrap response authenticates the root SSH host key. The test
passes the reviewed pair storage helper the loopback address and fixture port.
The helper's production privilege, command, authentication and configuration
logic are unchanged.

Use the approved Linux builder with the shared queue held and a fresh
owner-only output directory in the rehearsal scratch dataset. The Debian
image and QEMU, mtools, dosfstools, OVMF, SSH and SFTP inputs are the same
reviewed tools and image used for the stock installer proof. The fixture
uses no RAM installer or NixOS build. Pass the reviewed SFTP helper file and
its independently checked source digest. In a split worktree, pass the
helper from its reviewed staging directory.

```sh
systemd-run --user --wait --collect --pipe --unit=terrace-pair-sftp-vm \
  --property=RuntimeMaxSec=660 --property=TimeoutStopSec=15 \
  --property=KillMode=control-group \
  direnv exec . python3 -B infra/nixos/test_pair_sftp_vm.py "$pair_vm_output" \
    --base "$debian_image" --helper "$pair_sftp_helper" \
    --helper-sha256 "$pair_sftp_helper_sha" --port "$loopback_port" \
    --qemu "$qemu" --qemu-img "$qemu_img" --mkfs-vfat "$mkfs_vfat" --mcopy "$mcopy" \
    --ovmf-code "$ovmf/FV/OVMF_CODE.fd" --ovmf-vars "$ovmf/FV/OVMF_VARS.fd" \
    --ssh "$ssh_tool" --sftp "$sftp_tool"
```

The fixture creates two role accounts with distinct synthetic reader and
writer keys. Each writer uploads and downloads bytes in its own repository.
Each reader downloads the same bytes and is denied writes, renames and
deletion. The alternate role's repository already holds a file when both
cross-role reads are denied. The test also checks denied alternate-account
logins, cross-role writes and shell commands. It then uses the native purge
helper and independently checks both account names, key files and the exact
run tree are absent. The root SSH session still works and an unrelated
guest marker remains. All guest-local modifications are confined to the
disposable overlay.

On success the private `pair-sftp-vm.json` receipt records the verified
role rules, purge, stopped guest, absent temporary QMP directory and
unchanged Debian image. Failure records the completed facts and failing
stage without SSH output, serial logs or credential contents. The fixture
removes its owned guest overlay and temporary keys when it exits.
