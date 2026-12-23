# The units behind each Terrace service: the one list monitoring derives from.
{
  identity = ["keycloak" "postgresql" "nginx"];
  website = ["terrace-cms" "terrace-web" "postgresql"];
  websiteGateway = ["nginx"];
  windmill = ["podman-terrace-windmill-server" "podman-terrace-windmill-worker"];
  documenso = ["terrace-documenso"];
  vaultwarden = ["vaultwarden" "nginx"];
  singleNode = ["k3s"];
  relay = ["headscale" "nginx"];
  homeAssistant = ["home-assistant"];
  frigate = ["frigate" "go2rtc"];
  tailnet = ["tailscaled"];
}
