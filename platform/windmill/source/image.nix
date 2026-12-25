{
  pkgs,
  app,
  runtime,
  patch,
  version,
  rev,
}: let
  # Use the same store-path inputs as replaceDependencies uses when it
  # reaches a tool transitively via Windmill. Otherwise each tool gets
  # a second, identical rewrite with a different derivation input.
  patchedTool = drv:
    if patch == null
    then drv
    else patch (builtins.storePath (builtins.readFile (pkgs.writeText "windmill-tool-path" (toString drv))));
  coreutils = patchedTool pkgs.coreutils;
  commands = [app (patchedTool pkgs.bash) coreutils] ++ map patchedTool [runtime.curl runtime.gitMinimal pkgs.flock runtime.python312 pkgs.procps];
  contents = commands ++ [pkgs.cacert pkgs.tzdata];
in {
  # Keep the same runtime roots as the image, including tools outside the app closure.
  runtimeRoot = pkgs.linkFarm "windmill-runtime-${version}" (pkgs.lib.imap0 (i: path: {
      name = toString i;
      inherit path;
    })
    contents);
  image = pkgs.dockerTools.buildLayeredImage {
    name = "terrace/windmill";
    tag = version;
    inherit contents;
    extraCommands = ''
      mkdir -p etc usr/src/app usr/bin tmp var/tmp
      chmod 1777 tmp var/tmp
      ln -s ${coreutils}/bin/env usr/bin/env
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
        "PATH=${pkgs.lib.makeBinPath commands}"
        # Upstream gives a new instance Python 3.13; the image carries only this one.
        "INSTANCE_PYTHON_VERSION=${runtime.python312.pythonVersion}"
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
  };
}
