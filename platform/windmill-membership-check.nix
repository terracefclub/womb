# Runs the repository's membership flow in Terrace's Nix-built Windmill: its own HTTP
# trigger, a realistic Documenso webhook delivered more than once, a real worker, the
# replay-safe roster script with its pinned packages, and stand-ins for Documenso and Google Sheets. No outside address is reachable from the guest.
let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  source = import ./windmill/source;
  clean = import ./clean-source.nix;
  image = "${source.image.imageName}:${source.image.imageTag}";
  flow = pkgs.runCommand "terrace-membership-flow" {nativeBuildInputs = [(pkgs.python3.withPackages (ps: [ps.pyyaml]))];} ''
    mkdir "$out"
    python ${./windmill-functional/membership-flow-package.py} ${clean ../windmill/f/Membership} "$out"
    cp ${clean ../tests/membership/fixtures}/*.json "$out"
  '';
  python = import ./windmill-functional/membership-python.nix {inherit pkgs;};
  inherit (builtins.fromJSON (builtins.readFile ./windmill-functional/membership-wheels.json)) wheels;
  # As in windmill.nix: these exact packages come from the mounted closure, not from PyPI.
  local = pkgs.lib.concatMapStringsSep "," (row: "^${row.name}==${pkgs.lib.replaceStrings ["."] ["[.]"] row.version}$") wheels;
  options = "--network=host --userns=host --read-only --cap-drop=ALL --security-opt=no-new-privileges --tmpfs=/tmp:rw,nodev,nosuid,mode=1777,size=512m,notmpcopyup";
in
  pkgs.testers.runNixOSTest {
    name = "terrace-windmill-membership";
    nodes.host = {
      virtualisation = {
        memorySize = 4096;
        cores = 4;
        diskSize = 16384;
        podman.enable = true;
      };
      documentation.enable = false;
      environment.systemPackages = [pkgs.python3 pkgs.postgresql_18];
      services.postgresql = {
        enable = true;
        package = pkgs.postgresql_18;
        authentication = pkgs.lib.mkForce "local all all trust\nhost all all 127.0.0.1/32 trust";
      };
    };
    testScript = ''
      host.start()
      host.wait_for_unit("postgresql.target")
      host.succeed("runuser -u postgres -- psql -c 'CREATE ROLE windmill SUPERUSER LOGIN' -c 'CREATE DATABASE windmill OWNER windmill'")
      host.succeed("podman load --input ${source.image}", timeout=600)
      host.succeed(
          "podman run --detach --name windmill --pull=never ${options}"
          " --env DATABASE_URL=postgres://windmill@127.0.0.1/windmill --env MODE=standalone --env NUM_WORKERS=2"
          " --env SERVER_BIND_ADDR=127.0.0.1 --env PORT=8000 --env BASE_URL=http://127.0.0.1:8000"
          " --volume=${python}:/run/terrace-membership-python:ro --env ADDITIONAL_PYTHON_PATHS=/run/terrace-membership-python"
          " --env 'PIP_LOCAL_DEPENDENCIES=${local}'"
          " --env DISABLE_NSJAIL=true --env FAVOR_UNSHARE_PID=false ${image}"
      )
      try:
          host.wait_until_succeeds("curl --fail --silent http://127.0.0.1:8000/api/version", timeout=300)
          print(host.succeed("python3 -B ${./windmill-functional/membership-flow-proof.py} ${flow}", timeout=600))
      except Exception:
          print(host.execute("podman logs --tail 60 windmill 2>&1")[1])
          raise
    '';
  }
