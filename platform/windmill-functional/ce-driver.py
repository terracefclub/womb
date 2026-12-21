# Included in the NixOS test driver. All SQL and destructive operations run in
# the marked guest, with both generations of writers stopped.
def ce_database(phase):
    command = "python -B /etc/windmill-ce/ce_recovery.py " + phase
    assert host.succeed(command, timeout=180).strip() == "Windmill CE " + phase + " passed."


def ce_start(mode):
    name = "terrace-ce-windmill-" + mode
    unit = "podman-" + name + ".service"
    host.succeed("systemctl start " + unit, timeout=300)
    host.wait_for_unit(unit, timeout=45)
    version = "1.917.0"
    expected = host.succeed("podman image inspect --format '{{.Id}}' ghcr.io/windmill-labs/windmill:" + version).strip()
    actual = host.succeed("podman container inspect --format '{{.Image}}' " + name).strip()
    assert len(expected.removeprefix("sha256:")) == 64
    assert actual.removeprefix("sha256:") == expected.removeprefix("sha256:")
    if mode != "worker":
        port = "18003" if mode == "migrate" else "18001"
        request = "curl -fsS --max-time 5 http://127.0.0.1:" + port + "/api/version"
        host.wait_until_succeeds(request + " >/dev/null", timeout=120)
        # Unauthenticated 1.917 reports only its edition. Bind the release to
        # the exact image loaded above, including for the worker.
        assert host.succeed(request).strip() == "CE"
        client.fail("nc -z -w 2 host " + port, timeout=5)


def ce_stop():
    for mode in ("worker", "server"):
        stopped("podman-terrace-ce-windmill-" + mode + ".service")
    host.succeed("test ! -e /run/terrace-windmill-ready")


def run_ce():
    bootstrap = "terrace-ce-windmill-bootstrap.service"
    approvals = "/var/lib/terrace-windmill-inputs/bootstrap.json"
    with subtest("original CE snapshot and isolated migration with closed ingress"):
        ce_database("save")
        ce_start("migrate")
        assert host.succeed(CURL + "--silent --max-time 5 -o /dev/null -w '%{http_code}' https://windmill.terrace.invalid/api/version").strip() == "503"
        gate = "cd /etc/windmill-ce && python -B -c 'import ce_recovery as ce; ce.require_version(ce.CE_VERSION)'"
        host.wait_until_succeeds(gate + " 2>/dev/null", timeout=120)
        stopped("podman-terrace-ce-windmill-migrate.service")
    for stage in ("migration", "fresh restore"):
        with subtest("CE individual OIDC and original roster job after " + stage):
            if stage == "fresh restore":
                ce_database("restore")
            ce_start("server")
            host.succeed("systemctl start " + bootstrap, timeout=150)
            ce_start("worker")
            browser("verify", ce=True)
            if stage == "fresh restore":
                host.succeed("cp -p " + approvals + " /root/ce-original.json")
                revoke(bootstrap)
                client.succeed("rm /root/windmill-functional/revocation.json")
            ce_stop()
    with subtest("rollback to original CE snapshot and original approvals"):
        ce_database("rollback")
        host.succeed("cp -p /root/ce-original.json " + approvals + " && rm /root/ce-original.json")
        host.succeed("test ! -e /var/lib/terrace-windmill-ce-proof")
