let
  packageSet = builtins.fetchTree {
    type = "github";
    owner = "NixOS";
    repo = "nixpkgs";
    rev = "23bf3288d87fd6d46b0f2ef6e7050b770839f5d6";
    narHash = "sha256-NxW4dvb9hbBje56jymYsBWiG0ychvcbDJknuLDnO7zE=";
  };
  pkgs = import packageSet.outPath {
    system = "x86_64-linux";
    config = {};
    overlays = [];
  };
  inherit (pkgs) lib;
  version = "2.21.1";
  pin = builtins.fromJSON (builtins.readFile ../image.json);
  revision = "8707e33c124e4b1a68dde92d5e05178c9aabd0be";
  src = pkgs.fetchFromGitHub {
    owner = "documenso";
    repo = "documenso";
    rev = revision;
    hash = "sha256-Li8tLI995JBCCkCUTY3HCe56Hp7xtGLDVjsS+Dsk98s=";
  };
  nodeRuntime = assert pkgs.nodejs-slim_24.version == pkgs.nodejs.version; pkgs.nodejs-slim_24;
  node = lib.getExe' nodeRuntime "node";
  addonHeaders = pkgs.fetchurl {
    url = "https://registry.npmjs.org/node-addon-api/-/node-addon-api-8.9.2.tgz";
    hash = "sha512-VijLXbi3UACN69I0JVXJsX4tjACjNoQDgv2gTF6sx2wWEi8tkSg2eX8p5gSIFi8z2+DL3oHmY6OyKce38SDolg==";
  };
  workingDir = "/app/apps/remix";
  entry = "build/server/main.js";
  engines = {
    PRISMA_QUERY_ENGINE_LIBRARY = "${lib.getLib pkgs.prisma-engines_6}/lib/libquery_engine.node";
    PRISMA_QUERY_ENGINE_BINARY = lib.getExe' pkgs.prisma-engines_6 "query-engine";
    PRISMA_SCHEMA_ENGINE_BINARY = lib.getExe' pkgs.prisma-engines_6 "schema-engine";
  };
  lockPatches = pkgs.documenso.patches ++ [./npm-security.patch];
  npmDeps = pkgs.fetchNpmDeps {
    name = "terrace-documenso-${version}-npm-deps";
    inherit src;
    patches = lockPatches;
    fetcherVersion = 2;
    hash = "sha256-Anu8NXv2jYY6/QihhgH90l55VDkczjtlBYNx9vxBFwk=";
  };
  built = assert pkgs.documenso.version == version && pin.version == "v" + version;
    pkgs.documenso.overrideAttrs (old: {
      pname = "terrace-documenso-source";
      inherit src npmDeps;
      patches = lockPatches ++ [./mailchannels.patch];
      env =
        old.env
        // engines
        // {
          DOCKER_OUTPUT = "1";
          HUSKY = "0";
          NODE_OPTIONS = "--max-old-space-size=8192";
          # Public placeholders used by upstream's build stage.
          NEXT_PRIVATE_ENCRYPTION_KEY = "CAFEBABE";
          NEXT_PRIVATE_ENCRYPTION_SECONDARY_KEY = "DEADBEEF";
          NEXT_PUBLIC_BASE_PATH = "";
        };
      # The bundled Sharp/libvips pair crashes at module load after ELF fixup.
      nativeBuildInputs = old.nativeBuildInputs ++ [pkgs.python3];
      preBuild =
        old.preBuild
        + ''
          rm -rf node_modules/@img/sharp-{libvips-,}linux-x64
          (
            cd node_modules/sharp
            mkdir -p node_modules/node-addon-api
            tar -xzf ${addonHeaders} -C node_modules/node-addon-api --strip-components=1
            pkg-config --atleast-version=8.18.7 vips-cpp
            cd src
            export SHARP_FORCE_GLOBAL_LIBVIPS=1
            node-gyp rebuild --nodedir=${pkgs.nodejs} --jobs=2
            # Discard gyp makefiles and object files that retain the build toolchain.
            addon=sharp-linux-x64-0.35.5.node
            mv "build/Release/$addon" .
            rm -rf build ../node_modules/node-addon-api
            mkdir -p build/Release
            mv "$addon" build/Release/
          )
        '';
      # Keep the workspace/module layout. Terrace runs migration separately.
      installPhase = ''
        runHook preInstall
        mkdir -p "$out"
        cp -r . "$out/"
        runHook postInstall
      '';
    });
  app =
    pkgs.runCommand "terrace-documenso-runtime-${version}" {
      pname = "terrace-documenso-runtime";
      inherit version;
      disallowedReferences = [built pkgs.nodejs];
    } ''
      mkdir -p "$out" "$TMPDIR/home"
      export HOME="$TMPDIR/home"
      cp -a ${built}/. "$out/"
      chmod -R u+w "$out"
      cd "$out"
      ${node} ${./runtime.cjs} ${pkgs.nodejs}/lib/node_modules/npm/node_modules/@npmcli/arborist
      rm -rf node_modules/react-email/dist/cli node_modules/.bin .turbo
      rm -rf node_modules/sharp/src/node_modules node_modules/aws-crt/format-check.py
      # Avoid shipping npm and Corepack through patched build-time shebangs.
      find . -type f -perm /111 -exec grep -IlZF '#!${pkgs.nodejs}/bin/node' {} + \
        | xargs -0 -r sed -i '1s|^#!${pkgs.nodejs}/bin/node$|#!${node}|'
      for artifact in apps/remix/build/server/main.js node_modules/prisma/build/index.js \
        node_modules/.prisma/client/index.js packages/prisma/schema.prisma; do
        test -s "$artifact"
      done
    '';
  commands = [nodeRuntime pkgs.bash pkgs.coreutils pkgs.openssl];
  runtime = commands ++ [pkgs.cacert pkgs.freefont_ttf];
  image = pkgs.dockerTools.buildLayeredImage {
    name = "terrace/documenso-source";
    tag = version;
    # Keep the workspace below /app. Adding it to contents would also copy it into /.
    contents = runtime;
    extraCommands = ''
      mkdir -p etc tmp
      chmod 1777 tmp
      ln -s ${app} app
      echo 'nodejs:x:1001:1001:Documenso:/tmp:/bin/bash' > etc/passwd
      echo 'nodejs:x:1001:' > etc/group
      echo 'hosts: files dns' > etc/nsswitch.conf
    '';
    config = {
      Entrypoint = [node];
      Cmd = [entry];
      WorkingDir = workingDir;
      User = "1001:1001";
      ExposedPorts."3000/tcp" = {};
      Env =
        [
          "PATH=${lib.makeBinPath commands}"
          "HOME=/tmp"
          "HOSTNAME=0.0.0.0"
          "NODE_ENV=production"
          "PORT=3000"
          "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
        ]
        ++ lib.mapAttrsToList (name: path: "${name}=${path}") engines;
      Labels = {
        "org.opencontainers.image.source" = "https://github.com/documenso/documenso";
        "org.opencontainers.image.version" = version;
        "org.opencontainers.image.revision" = revision;
      };
    };
  };
  contract =
    pkgs.runCommand "terrace-documenso-source-contract-${version}" {
      nativeBuildInputs = [pkgs.openssl];
      inherit (engines) PRISMA_QUERY_ENGINE_LIBRARY PRISMA_QUERY_ENGINE_BINARY PRISMA_SCHEMA_ENGINE_BINARY;
    } ''
      mkdir -p "$out" "$TMPDIR/home"
      export HOME="$TMPDIR/home"
      # Node strips types outside node_modules. Exercise the shipped adapter
      # against its installed dependencies and a synthetic HTTP response.
      mkdir mail
      cp ${app}/packages/email/transports/{mailchannels,normalize-headers}.ts mail/
      cp ${./check-mail.mjs} mail/check.mjs
      printf '%s\n' '{"type":"module"}' > mail/package.json
      ln -s ${app}/node_modules mail/node_modules
      timeout 15 ${node} mail/check.mjs
      cd ${app}/apps/remix
      # Check the packaged CLI's migration entry without contacting a database.
      export CHECKPOINT_DISABLE=1 PRISMA_HIDE_UPDATE_MESSAGE=1
      timeout 15 ${node} ../../node_modules/prisma/build/index.js migrate deploy --help > "$TMPDIR/prisma-help"
      grep -F -- '--schema' "$TMPDIR/prisma-help" >/dev/null
      timeout 30 ${node} ${./check-runtime.cjs} 3>"$out/receipt.json" >/dev/null
      test -s "$out/receipt.json"
    '';
  runtimeRoot =
    (pkgs.linkFarm "documenso-runtime-${version}" (lib.imap0 (i: path: {
      name = toString i;
      inherit path;
    }) (runtime ++ [app pkgs.prisma-engines_6]))).overrideAttrs {
      pname = "documenso-runtime";
      inherit version;
    };
in {
  inherit runtimeRoot app contract image revision src version;
  inherit npmDeps;
}
