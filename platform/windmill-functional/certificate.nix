# Synthetic CA, random build-time keys: referenced by store path only (see
# ../windmill-test.nix and ../test-trust.nix), never copied into a cached bundle.
{pkgs}:
pkgs.runCommand "terrace-windmill-functional-proof-ca" {nativeBuildInputs = [pkgs.openssl];} ''
  mkdir $out
  openssl req -x509 -nodes -newkey rsa:2048 -keyout ca-key.pem -out $out/ca.pem -days 3650 \
    -subj /CN=TerraceWindmillSyntheticCA -addext basicConstraints=critical,CA:TRUE \
    -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1
  openssl req -new -nodes -newkey rsa:2048 -keyout $out/key.pem -out request.pem \
    -subj /CN=windmill.terrace.invalid >/dev/null 2>&1
  cat >extensions <<'EXTENSIONS'
  basicConstraints=critical,CA:FALSE
  keyUsage=critical,digitalSignature,keyEncipherment
  extendedKeyUsage=serverAuth
  subjectAltName=DNS:windmill.terrace.invalid,DNS:identity.terrace.invalid
  EXTENSIONS
  openssl x509 -req -in request.pem -CA $out/ca.pem -CAkey ca-key.pem -CAcreateserial \
    -out $out/cert.pem -days 3650 -extfile extensions >/dev/null 2>&1
  openssl verify -purpose sslserver -verify_hostname windmill.terrace.invalid -CAfile $out/ca.pem $out/cert.pem >/dev/null
  openssl verify -purpose sslserver -verify_hostname identity.terrace.invalid -CAfile $out/ca.pem $out/cert.pem >/dev/null
''
