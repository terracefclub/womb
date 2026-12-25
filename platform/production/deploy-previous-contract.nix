# The realm producer of the previous website release (680ad56, deploy-previous-release.json), for proofs that
# move between two releases.
# Between the two releases the three pinned producer files differ only in realm-config.ts, by the two
# admin-events keys and their comment line. Removing exactly that must give back the file Womb pinned for 680ad56, byte for
# byte (its hash in the pin), so this is that release's producer, not an edited artifact. A later re-pin that
# changes realm-config.ts again fails here: then replace this with the then-previous producer.
{
  pkgs,
  # This release's producer (platform/identity-contract.nix).
  contract,
}: let
  pin = builtins.fromJSON (builtins.readFile ./deploy-previous-release.json);
in
  pkgs.runCommand "terrace-identity-contract-680ad56" {} ''
    cp -r ${contract}/. $out
    chmod -R u+w $out
    f=$out/identity/tools/realm-config.ts
    sed -i -e '/^\/\/ Admin events audit administrator changes to site accounts; details stay off/d' \
      -e 's/, adminEventsEnabled: true, adminEventsDetailsEnabled: false }$/ }/' $f
    echo "${pin.identity."identity/tools/realm-config.ts"}  $f" | sha256sum --check --status
  ''
