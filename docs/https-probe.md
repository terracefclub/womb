# Independent HTTPS probe

The one-shot probe in [Womb #106](https://github.com/terracefclub/womb/issues/106)
checks a credential-free GET and the verified leaf certificate on the same
connection. It exits after printing a single JSON array. Run independent checks
from an operator-controlled host outside the application host's failure domain.

| Surface | Connection | Example expectation |
| --- | --- | --- |
| `origin` | Explicit IP with the configured hostname for TLS verification, SNI and the HTTP Host header | Public route serves 200 directly from the application origin |
| `public` | DNS from the independent vantage, through the CDN when enabled | Public route serves 200 and protected routes return their exact configured denial |
| `private` | DNS from a separate trusted vantage with private access | A credential-free readiness route returns 200 or 204 and an unauthenticated management route returns its exact configured denial |

Run approval and endpoint review precede any traffic to real targets. Keep private
checks and their results on the trusted network. A public/CDN check is only ready
after origin acceptance. Use a selected harmless path for each expected response,
and only use a denial check where the selected vantage is supposed to receive an
HTTP response. A route denied by the network requires a separate network test.

## Run from a clean checkout

The probe requires Python 3 with TLS support. Use a regular JSON file with one
to eight checks, outside the checkout for operator inventory. This example is a
template using reserved names and documentation addresses. Substitute reviewed
values before running it.

```json
[
  {
    "id": "origin-home",
    "surface": "origin",
    "host": "site.example",
    "address": "192.0.2.10",
    "path": "/",
    "expect": 200
  },
  {
    "id": "edge-home",
    "surface": "public",
    "host": "site.example",
    "path": "/",
    "expect": 200
  },
  {
    "id": "edge-admin",
    "surface": "public",
    "host": "site.example",
    "path": "/admin",
    "expect": 404
  }
]
```

Use a separate file containing only `private` entries for the trusted vantage.
Each entry requires a unique short identifier suitable for logs, a lowercase DNS
hostname and a plain absolute path. The allowed response statuses are 200, 204,
401, 403 and 404. The optional `port` defaults to 443. The address override is
required for the origin and unavailable for the public and private surfaces.

```sh
direnv exec . python3 -I tools/https_probe.py --scope independent --config /path/to/independent.json
direnv exec . python3 -I tools/https_probe.py --scope private --config /path/to/private.json
direnv exec . python3 -B tests/platform/test_https_probe.py -v
```

The tests require OpenSSL to generate a temporary certificate. Their servers
listen only on localhost, use ephemeral ports and stop before the tests exit.
There are no test notifications.

The probe uses the runtime's default trusted roots. Supply `--ca-file` to use
an explicit PEM trust bundle for the entire invocation, such as on a private
test vantage. Set the leaf lifetime warning window with `--warn-days`
(default 14, inclusive). An expired, untrusted or wrong-host certificate fails
verification before the GET. An expiring certificate can still return a
successful HTTPS result alongside a TLS warning.

Exit 0 means all configured statuses and certificates passed. Exit 1 means at
least one check failed. Exit 2 means the arguments or configuration were
invalid. The result contains the configured identifier, surface, expected and
observed numeric statuses, and fixed HTTPS and TLS outcomes. There is at most
one request per check, with a five-second worker deadline covering DNS,
connection, TLS and the response headers. A worker that hits this deadline
can report a timeout without a separate TLS observation.

The probe sends no credentials, follows no redirects and stores no responses or
private evidence. A denial check can catch an unexpected status such as a 200
on a protected path. Status and leaf lifetime alone cannot establish the
contents of the response, cache isolation or successful authenticated use.
The calling operator or scheduler owns incident state, notifications,
retention and a separate heartbeat. Those controls and live routing acceptance
remain in [Womb #106](https://github.com/terracefclub/womb/issues/106).
