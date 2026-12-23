# Synthetic, with a random build-time key: a rebuild makes a different certificate
# under the same path, so clients reference this path (curl --cacert, the full
# rehearsal's /etc/terrace-relay-ca.pem) and nothing copies it (no security.pki).
{pkgs}:
pkgs.runCommand "terrace-relay-proof-certificate" {nativeBuildInputs = [pkgs.openssl];} ''
  mkdir -p $out
  openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes \
    -keyout $out/key.pem -out $out/cert.pem \
    -subj '/CN=relay' -addext 'subjectAltName=DNS:relay' 2>/dev/null
''
