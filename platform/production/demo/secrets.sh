# demo-secrets: the demonstration's external secrets, made in memory and stored encrypted, and the synthetic people's
# sign-in files for the browsers, under DEVICE_HOME (default /root). device.nix prepends the paths; without a certificate
# authority the server's certificate is made elsewhere.
device=${DEVICE_HOME:-/root}
umask 077
d=$(mktemp -d /dev/shm/demo.XXXXXX)
trap 'rm -rf "$d"' EXIT
if [[ -n $ca ]]; then
  openssl req -new -nodes -newkey rsa:2048 -sha256 -keyout "$d/key.pem" -out "$d/req.pem" -subj /CN=web.terrace.invalid 2>/dev/null
  openssl x509 -req -in "$d/req.pem" -CA "$ca/ca.pem" -CAkey "$ca/ca-key.pem" -set_serial "0x$(openssl rand -hex 8)" -days 30 -sha256 -extfile "$extension" -out "$d/cert.pem" 2>/dev/null
  terrace-secrets set app tls/key <"$d/key.pem"
  terrace-secrets set app tls/certificate <"$d/cert.pem"
fi

bun --no-env-file "$users/rehearsal-users.ts" >"$d/users.json"
terrace-secrets set app rehearsal/users-json --rehearsal <"$d/users.json"
jq -c '[{"local-member": ["user", "operator", true], "local-alumni": ["user", "operator", true], "local-editorial-admin": ["admin", "admin", false]} as $access
  | .[] | select($access[.username]) | $access[.username] as $a | {email, name: ("Synthetic " + .username), documents: $a[0], automation: $a[1], vault: $a[2]}]' \
  "$d/users.json" | terrace-secrets set app applications/people

openssl rand -hex 32 >"$d/passphrase"
openssl req -x509 -newkey rsa:2048 -sha256 -days 365 -nodes -keyout "$d/signing.key" -out "$d/signing.crt" -subj '/CN=Synthetic Demonstration Signing Only' \
  -addext basicConstraints=critical,CA:FALSE -addext keyUsage=critical,digitalSignature,nonRepudiation 2>/dev/null
openssl pkcs12 -export -inkey "$d/signing.key" -in "$d/signing.crt" -out "$d/signing.p12" -passout "file:$d/passphrase"
base64 -w0 "$d/signing.p12" | terrace-secrets set app applications/documenso/signing-certificate
terrace-secrets set app applications/documenso/signing-passphrase <"$d/passphrase"
install -m 0400 "$d/signing.crt" "$device/documenso-functional/signing.crt"

for service in documenso windmill; do
  jq -c '{users: [.[] | {username, email, password}]}' "$d/users.json" >"$device/$service-functional/credentials.json"
done
# Master passwords stay on the people's device: the server never sees them.
python3 - "$d/users.json" >"$device/vaultwarden-functional/credentials.json" <<'PYTHON'
import json, secrets, sys
names = ["local-member", "local-alumni", "local-unapproved"]
users = [user for user in json.load(open(sys.argv[1])) if user["username"] in names]
assert len(users) == 3
print(json.dumps({"users": [{key: user[key] for key in ["username", "email", "password"]} | {"masterPassword": secrets.token_urlsafe(40)} for user in users]}))
PYTHON
