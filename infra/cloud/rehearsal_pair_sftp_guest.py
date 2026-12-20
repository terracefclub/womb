"""Run as root only on the disposable stock storage VM, through its pinned SSH channel."""

import base64
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import time


def require(condition):
    if not condition:
        raise ValueError("disposable storage scope rejected")


def execute(*args):
    return subprocess.run(args, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=15).stdout.decode("ascii")


def create(path, data, mode):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL, mode), "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def safe_directory(path):
    if not path.exists():
        path.mkdir(mode=0o755)
        path.chmod(0o755)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022)


def validate_daemon(users, jail):
    execute("/usr/sbin/sshd", "-t")
    for user in ("root", *users):
        effective = execute("/usr/sbin/sshd", "-T", "-C", f"user={user},host=localhost,addr=127.0.0.1")
        rows = effective.splitlines()
        allowed = {item for row in rows if row.startswith("allowusers ") for item in row.split()[1:]}
        require(allowed == {"root", *users} and "authenticationmethods publickey" in rows
                and "passwordauthentication no" in rows and "kbdinteractiveauthentication no" in rows)
        if user != "root":
            require(f"chrootdirectory {jail}" in rows and "disableforwarding yes" in rows
                    and "permittty no" in rows and "authorizedkeysfile /etc/ssh/authorized_keys/%u" in rows
                    and "forcecommand none" in rows)
    execute("/bin/systemctl", "reload", "ssh")


def setup(request):
    run = request["run"]
    require(os.getuid() == 0 and re.fullmatch("[a-f0-9]{32}", run))
    roles = ["app", "relay"]
    users = [f"tr-{role}-w-{run[:8]}" for role in roles]
    root = Path("/srv/terrace-pair")
    jail = root / run
    cfg = Path("/etc/ssh/sshd_config.d") / f"90-terrace-pair-{run}.conf"
    keys = Path("/etc/ssh/authorized_keys")
    paths = [str(jail / "repository" / role) for role in roles]
    spec = request["spec"]
    require(spec["users"] == users and spec["paths"] == paths and spec["run"] == run
            and spec["chroot"] == str(jail) and time.time() < spec["expiry"])
    bootstrap = Path("/etc/ssh/sshd_config.d/00-terrace-bootstrap.conf")
    require("AllowUsers root" in bootstrap.read_text().splitlines())
    marker = jail / ".owner"
    ownership = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode("ascii")
    files = {}
    seen = set()
    for user, writer, reader in zip(users, spec["writerKeys"], spec["readerKeys"], strict=True):
        lines = []
        for raw, flag in ((writer, ""), (reader, "-R ")):
            pub = base64.b64decode(raw, validate=True).decode("ascii")
            require(re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68}", pub) and pub not in seen)
            seen.add(pub)
            lines.append(f'restrict,command="internal-sftp {flag}-d /" {pub}\n')
        files[keys / user] = "".join(lines).encode("ascii")
    accounts = ",".join(users)
    files[cfg] = f"""AllowUsers {' '.join(users)}
Match User {accounts}
    ChrootDirectory {jail}
    AuthorizedKeysFile /etc/ssh/authorized_keys/%u
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    DisableForwarding yes
    PermitTTY no
    PermitTunnel no
Match all
""".encode("ascii")
    if request["operation"] == "prepare":
        require(not any(os.path.lexists(path) for path in (jail, *files)))
        require(not set(users).intersection(entry.pw_name for entry in pwd.getpwall()))
        safe_directory(root)
        safe_directory(keys)
        safe_directory(jail)
        safe_directory(jail / "repository")
        create(marker, ownership, 0o600)
        for user, path in zip(users, paths, strict=True):
            execute("/usr/sbin/useradd", "--no-create-home", "--home-dir", "/", "--shell", "/bin/sh", user)
            entry = pwd.getpwnam(user)
            require(entry.pw_uid != 0)
            os.mkdir(path, 0o700)
            os.chown(path, entry.pw_uid, entry.pw_gid)
        for path, data in files.items():
            create(path, data, 0o644 if path != cfg else 0o600)
        validate_daemon(users, jail)
        return {"run": run, "host": request["host"], "roles": roles, "paths": paths,
                "writerKeys": True, "readerKeys": True, "chrooted": True, "verified": True}
    require(request["operation"] == "purge" and request["syntheticOnly"] is True)
    for path, expected in {**files, marker: ownership}.items():
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and path.read_bytes() == expected)
    require(not jail.is_symlink() and not root.is_symlink() and jail.resolve() == jail)
    for user, path in zip(users, paths, strict=True):
        entry = pwd.getpwnam(user)
        require(entry.pw_uid > 0 and entry.pw_uid == os.lstat(path).st_uid and entry.pw_dir == "/")
    for user in users:
        (keys / user).unlink()
    cfg.unlink()
    validate_daemon([], jail)
    # sshd and the per-user systemd manager can outlive the last SFTP request.
    # Access is already revoked. Only retry userdel's "in use" status.
    deadline = time.monotonic() + 32
    for user in users:
        while True:
            try:
                execute("/usr/sbin/userdel", user)
                break
            except subprocess.CalledProcessError as error:
                if error.returncode != 8 or time.monotonic() >= deadline:
                    raise
                time.sleep(1)
    shutil.rmtree(jail)
    return {"run": run, "removed": True, "absent": not os.path.lexists(jail),
            "usersRemoved": not set(users).intersection(entry.pw_name for entry in pwd.getpwall()),
            "sshdConfigRemoved": not any(os.path.lexists(path) for path in files)}


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(setup(json.load(sys.stdin)), separators=(",", ":")))
    except Exception as error:
        import traceback
        print(json.dumps({"failedLines": [f.lineno for f in traceback.extract_tb(error.__traceback__)
                                          if f.filename == "<string>"],
                          "commandStatus": getattr(error, "returncode", None)}))
        sys.exit(1)
