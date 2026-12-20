#!/usr/bin/env python3
"""Bounded, verification-required TLS 1.3 matrix for the synthetic Windmill guest."""
import json
import re
import shutil
import subprocess
import sys

HOST = "windmill.terrace.invalid"
ADDRESS = "127.0.0.1:443"
CA_FILE = "/etc/ssl/certs/ca-certificates.crt"
HYBRID = "X25519MLKEM768"
CLASSICAL = "X25519"
MATRIX = (
    ("hybrid_only", HYBRID, {HYBRID}),
    ("hybrid_first", f"{HYBRID}:{CLASSICAL}", {HYBRID}),
    ("classical_first", f"{CLASSICAL}:{HYBRID}", {HYBRID, CLASSICAL}),
    ("classical_only", CLASSICAL, {CLASSICAL}),
)
GROUP_RE = re.compile(r"^Negotiated TLS1\.3 group: ([A-Za-z0-9]+)$", re.MULTILINE)


class ProbeError(Exception):
    """Safe, non-diagnostic failure suitable for stderr."""


def handshake(openssl, groups):
    args = [
        openssl, "s_client", "-brief", "-connect", ADDRESS,
        "-servername", HOST, "-verify_hostname", HOST,
        "-verify_return_error", "-CAfile", CA_FILE,
        "-tls1_3", "-groups", groups,
    ]
    try:
        result = subprocess.run(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, timeout=10, check=False,
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise ProbeError("TLS handshake command failed") from None
    if result.returncode != 0:
        raise ProbeError("TLS handshake failed")
    output = result.stdout or ""
    if (re.findall(r"^Protocol version: (.+)$", output, re.MULTILINE) != ["TLSv1.3"]
            or re.findall(r"^Verification: (.+)$", output, re.MULTILINE) != ["OK"]):
        raise ProbeError("TLS verification or protocol check failed")
    matches = GROUP_RE.findall(output)
    if len(matches) != 1:
        raise ProbeError("TLS negotiated group missing or ambiguous")
    return matches[0]


def collect(openssl=None):
    openssl = openssl or shutil.which("openssl")
    if not openssl:
        raise ProbeError("OpenSSL is unavailable")
    result = {}
    for name, groups, allowed in MATRIX:
        negotiated = handshake(openssl, groups)
        if negotiated not in allowed:
            raise ProbeError("TLS negotiated an unexpected group")
        result[name] = negotiated
    return result


def main():
    try:
        groups = collect()
    except ProbeError as error:
        print(f"TLS matrix failed. {error}.", file=sys.stderr)
        return 1
    print(json.dumps(groups, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
