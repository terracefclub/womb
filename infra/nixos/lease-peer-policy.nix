# Synthetic scope for the disposable production-profile relay lease.
{lib, ...}: {
  terrace.relay.policy = {
    tagOwners = lib.genAttrs [
      "tag:rehearsal-application"
      "tag:rehearsal-private"
      "tag:rehearsal-denied"
    ] (_: ["rehearsal-synthetic@"]);
    acls = [
      {
        action = "accept";
        src = ["tag:rehearsal-application"];
        dst = ["tag:rehearsal-private:18444"];
      }
    ];
  };
  # Clients reach this rehearsal control and DERP endpoint through the pinned
  # operator SSH forward. They resolve the relay name inside their own namespace.
  services.headscale.settings.derp.server.ipv4 = lib.mkForce "127.0.0.1";
}
