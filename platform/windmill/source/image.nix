{
  pkgs,
  app,
  version,
  rev,
}: let
  runtime = with pkgs; [app bash coreutils cacert curl gitMinimal tzdata util-linux python312 procps];
in
  pkgs.dockerTools.buildLayeredImage {
    name = "terrace/windmill";
    tag = version;
    contents = runtime;
    extraCommands = ''
      mkdir -p etc usr/src/app usr/bin tmp var/tmp
      chmod 1777 tmp var/tmp
      ln -s ${pkgs.coreutils}/bin/env usr/bin/env
      echo 'windmill:x:44123:44123:Windmill:/tmp:/bin/bash' > etc/passwd
      echo 'windmill:x:44123:' > etc/group
      echo 'hosts: files dns' > etc/nsswitch.conf
    '';
    config = {
      Cmd = ["${app}/bin/windmill"];
      WorkingDir = "/usr/src/app";
      User = "44123:44123";
      ExposedPorts."8000/tcp" = {};
      Env = [
        "PATH=${pkgs.lib.makeBinPath runtime}"
        "HOME=/tmp"
        "TZ=Etc/UTC"
        "TZDIR=${pkgs.tzdata}/share/zoneinfo"
        "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
      ];
      Labels = {
        "org.opencontainers.image.source" = "https://github.com/windmill-labs/windmill";
        "org.opencontainers.image.version" = version;
        "org.opencontainers.image.revision" = rev;
      };
    };
  }
