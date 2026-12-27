# The people's device in the demonstration: the browsers, the synthetic visitors and the program that makes their
# accounts. A virtual machine in test.nix; for a rented server, `box` gives them the same paths on the build machine.
{
  pkgs,
  # The members' identity contract of the website (rehearsal-users.ts reads it).
  contract,
  # The demonstration's certificate authority and the extension file of its server certificate, when `secrets` makes
  # that certificate too.
  ca ? "",
  extension ? "",
}: let
  lib = pkgs.lib;
  trust = "/etc/terrace-rehearsal-ca.pem";
  tool = pkgs.callPackage ../package.nix {};
  python = pkgs.python3.withPackages (ps: [ps.playwright]);
  browser = name: program:
    pkgs.writeShellScriptBin "demo-${name}-browser" ''
      export SSL_CERT_FILE=${trust} NODE_EXTRA_CA_CERTS=${trust} TERRACE_BROWSER_BINARY=${pkgs.chromium}/bin/chromium
      exec ${python}/bin/python3 ${program} "$@"
    '';
  users = pkgs.runCommand "terrace-demo-users" {} ''
    mkdir $out
    cp -r ${contract}/. $out/
    cp ${../rehearsal-users.ts} $out/rehearsal-users.ts
  '';
  names = ["web" "cms" "identity" "documents" "windmill" "vault"];
in rec {
  secrets = pkgs.writeShellApplication {
    name = "demo-secrets";
    runtimeInputs = [tool pkgs.openssl pkgs.bun pkgs.jq pkgs.python3 pkgs.coreutils];
    text = "ca='${ca}' extension='${extension}' users=${users}\n" + builtins.readFile ./secrets.sh;
  };
  packages = [
    pkgs.curl
    pkgs.jq
    pkgs.nssTools
    pkgs.openssl
    pkgs.python3
    (browser "documenso" ../../documenso/functional-browser.py)
    (browser "windmill" ../../windmill-functional/functional-browser.py)
    (browser "vaultwarden" ../../vaultwarden/browser.py)
  ];
  etc = {
    "terrace-demo-load.py" = ./load.py;
    "windmill-roster" = import ../../windmill-functional/roster-package.nix {inherit pkgs;};
    "documenso-signing-proof.py" = ../../documenso/signing-proof.py;
  };

  # terrace-demo-device HOME CA SOCKET COMMAND: run a shell command where /root is HOME, the demonstration's names lead
  # to this box alone, and its port 443 leads to SOCKET, the near end of an SSH forward to the server. No other network,
  # no file of the build machine beyond the Nix store, no privilege: everything ends with the command.
  box = let
    environment = pkgs.buildEnv {
      name = "terrace-demo-device-environment";
      paths = packages ++ [pkgs.bash pkgs.coreutils pkgs.gnugrep pkgs.gnused pkgs.findutils pkgs.procps];
      pathsToLink = ["/bin"];
    };
    file = name: text: "${pkgs.writeText "terrace-demo-device-${name}" text}";
    start = pkgs.writeShellScript "terrace-demo-device-start" ''
      ${pkgs.socat}/bin/socat TCP-LISTEN:443,bind=127.0.0.1,fork,reuseaddr UNIX-CONNECT:/run/https/''${1##*/} &
      for _ in $(seq 100); do (exec 3<>/dev/tcp/127.0.0.1/443) 2>/dev/null && break; sleep 0.1; done
      code=0
      bash -euo pipefail -c "$2" </dev/null || code=$?
      kill %1
      exit "$code"
    '';
  in
    pkgs.writeShellScriptBin "terrace-demo-device" ''
      set -euo pipefail
      [[ $# == 4 && -d $1 && -f $2 && -S $3 ]] || { echo 'usage: terrace-demo-device HOME CA SOCKET COMMAND' >&2; exit 2; }
      exec ${pkgs.bubblewrap}/bin/bwrap --unshare-all --unshare-user --die-with-parent --new-session --uid 0 --gid 0 --cap-add CAP_NET_BIND_SERVICE \
        --clearenv --setenv PATH ${environment}/bin --setenv HOME /root --setenv LANG C.UTF-8 --setenv FONTCONFIG_FILE ${pkgs.makeFontsConf {fontDirectories = [pkgs.dejavu_fonts];}} \
        --ro-bind /nix/store /nix/store --proc /proc --dev /dev --tmpfs /tmp --bind "$1" /root --ro-bind "$(dirname "$3")" /run/https \
        --symlink ${environment}/bin /bin --symlink ${pkgs.coreutils}/bin /usr/bin --ro-bind "$2" ${trust} \
        --ro-bind ${file "passwd" "root:x:0:0:root:/root:/bin/bash\n"} /etc/passwd --ro-bind ${file "group" "root:x:0:\n"} /etc/group \
        --ro-bind ${file "nsswitch" "hosts: files\n"} /etc/nsswitch.conf \
        --ro-bind ${file "hosts" "127.0.0.1 localhost ${lib.concatMapStringsSep " " (name: "${name}.terrace.invalid") names}\n"} /etc/hosts \
        ${lib.concatStringsSep " " (lib.mapAttrsToList (name: source: "--ro-bind ${source} /etc/${name}") etc)} \
        --chdir /root ${start} "$3" "$4"
    '';
}
