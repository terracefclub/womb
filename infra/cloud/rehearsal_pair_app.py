"""Run the website, CMS and Keycloak witness on the paired app endpoint."""

from dataclasses import dataclass
import errno
from pathlib import Path
import socket
import time

import rehearsal_lease as lease
import rehearsal_production_pair as pair
from rehearsal_pair_app_probe import PRIVATE_PORTS


APP_CHECKS = ("memberReadAllowed", "guestMemberReadDenied", "memberAdminDenied", "appMutationDenied",
              "directPrivateAccessDenied")
NATIVE = Path(__file__).with_name("rehearsal_pair_app_probe.py")
EXECUTE = r"""
[[ $role == app ]]
exec python3 -I -B -c "$1" "$2"
"""


@dataclass(frozen=True)
class AppObserved:
    state: dict
    checks: dict
    observed_at: int


class PairApp:
    """Paired controller callback for one app endpoint per checkpoint."""

    def __init__(self, ssh, *, now=time.time, connect=socket.create_connection):
        self.ssh = ssh
        self.now = now
        self.connect = connect

    def _connection(self, call, endpoint, port):
        if call.interrupted():
            raise InterruptedError
        left = call.deadline - call.monotonic()
        pair.require(left > 4, "application network observation deadline reached")
        try:
            with self.connect((endpoint.address, port), timeout=2):
                return True
        except TimeoutError:
            return False
        except OSError as error:
            pair.require(error.errno in (errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ETIMEDOUT),
                         "application port check unavailable")
            return False

    def _run(self, call, endpoint, *, mode, phase, step):
        try:
            pair.require(endpoint.host.role == "app" and endpoint.host.phase == phase and call.step == step,
                         "application witness endpoint outside the synthetic checkpoint")
            if call.interrupted():
                raise InterruptedError
            data = self.ssh(call, endpoint, EXECUTE, (NATIVE.read_text(encoding="utf-8"), mode),
                            seconds=190 if mode == "seed" else 90, reserve=12)
            state = lease.parse_json(data)
            pair.require(type(state) is dict and set(state) == set(pair.ROLE_DATA["app"])
                         and all(map(pair.is_digest, state.values())), "application witness returned malformed state")
            pair.require(self._connection(call, endpoint, 22)
                         and not any(self._connection(call, endpoint, port) for port in PRIVATE_PORTS)
                         and self._connection(call, endpoint, 22), "application private listener is reachable")
            if call.interrupted():
                raise InterruptedError
            pair.require(call.monotonic() < call.deadline, "application witness deadline reached")
            return AppObserved(state, dict.fromkeys(APP_CHECKS, True), int(self.now()))
        except InterruptedError:
            raise
        except Exception:
            raise pair.Refused("synthetic application witness did not verify") from None

    def seed(self, call, endpoint):
        return self._run(call, endpoint, mode="seed", phase="original", step="seed-and-check")

    def observe(self, call, endpoint):
        return self._run(call, endpoint, mode="observe", phase="replacement", step="verify-replacement")
