let
  packageSet = builtins.fetchTree {
    type = "github";
    owner = "NixOS";
    repo = "nixpkgs";
    rev = "85ad338343c310af7152290c75b502628792a125";
    narHash = "sha256-s24U6QEquFIWD/QRAApoIJhsg06TAN4YRSP4P7sf5o4=";
  };
  pkgs = import packageSet.outPath {
    system = "x86_64-linux";
    config = {};
    overlays = [(import ./graphics.nix)];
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
  nodeRuntime = assert pkgs.nodejs-slim_26.version == pkgs.nodejs.version; pkgs.nodejs-slim_26;
  buildNode = lib.getExe' nodeRuntime "node";
  addonHeaders = pkgs.fetchurl {
    url = "https://registry.npmjs.org/node-addon-api/-/node-addon-api-8.9.2.tgz";
    hash = "sha512-VijLXbi3UACN69I0JVXJsX4tjACjNoQDgv2gTF6sx2wWEi8tkSg2eX8p5gSIFi8z2+DL3oHmY6OyKce38SDolg==";
  };
  workingDir = "/app/apps/remix";
  entry = "build/server/main.js";
  prismaEngines = assert pkgs.prisma-engines_6.version == "6.19.3";
    pkgs.prisma-engines_6.overrideAttrs (old: let
      patches = old.patches ++ [./prisma-rust-security.patch ./prisma-mongodb-hickory-security.patch ./prisma-borsh-fix.patch ./prisma-lexical.patch ./prisma-drop-base36.patch];
    in {
      inherit patches;
      # Keep the Prisma PgBouncer fork and patch the writable Cargo vendor copy.
      postPatch =
        (old.postPatch or "")
        + ''
          patchCrate() {
            local crate=$1 strip=$2 fix=$3
            local matches=("$cargoDepsCopy"/source-*/"$crate")
            test "''${#matches[@]}" -eq 1 && test -d "''${matches[0]}" || exit 1
            patch -d "''${matches[0]}" --batch --fuzz=0 -p"$strip" < "$fix"
          }
          patchCrate cuid1-0.1.0 1 ${./cuid1-manifest.patch}
          patchCrate mysql_async-0.31.3 1 ${./mysql-async-lexical.patch}
          patchCrate mysql_common-0.29.2 1 ${./mysql-common-lexical.patch}
          patchCrate postgres-protocol-0.6.8 2 ${./prisma-postgres-scram.patch}
          patchCrate tokio-postgres-0.7.13 2 ${./prisma-tokio-postgres-row.patch}
        '';
      cargoDeps = pkgs.rustPlatform.fetchCargoVendor {
        inherit (old) pname version src;
        inherit patches;
        hash = "sha256-wFeKAd54Imq+SCDcvoLh5w+APdOoKQJZ/UknRQ6LMJY=";
      };
    });
  enginePaths = package: {
    PRISMA_QUERY_ENGINE_LIBRARY = "${lib.getLib package}/lib/libquery_engine.node";
    PRISMA_QUERY_ENGINE_BINARY = lib.getExe' package "query-engine";
    PRISMA_SCHEMA_ENGINE_BINARY = lib.getExe' package "schema-engine";
  };
  lockPatches = pkgs.documenso.patches ++ [./npm-security.patch ./npm-compat-security.patch ./npm-papaparse.patch ./npm-parser-axios-security.patch ./npm-bullmq.patch];
  npmDeps = pkgs.fetchNpmDeps {
    name = "terrace-documenso-${version}-npm-deps";
    inherit src;
    patches = lockPatches;
    fetcherVersion = 2;
    hash = "sha256-npYrOeQUFrD2i9aYBeCgXOJI8cgWNWzAY8lLRmOJUD4=";
  };
  built = assert pkgs.documenso.version == version && pin.version == "v" + version;
    (pkgs.documenso.override {prisma-engines_6 = prismaEngines;}).overrideAttrs (old: {
      pname = "terrace-documenso-source";
      inherit src npmDeps;
      patches = lockPatches ++ [./mailchannels.patch ./npm-zod-v3-bounds.patch];
      env =
        old.env
        // (enginePaths prismaEngines)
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
          # Node 26 removed recursive rmdir. Keep the generator's directory-only guard.
          substituteInPlace node_modules/zod-prisma-types/dist/classes/directoryHelper.js \
            --replace-fail \
              '            fs_1.default.rmdirSync(path, { recursive: true });' \
              $'            if (!fs_1.default.lstatSync(path).isDirectory()) {\n                throw new Error("Expected a directory");\n            }\n            fs_1.default.rmSync(path, { recursive: true });'
          node ${./checks/test_documenso_generator.cjs} node_modules/zod-prisma-types/dist/classes/directoryHelper.js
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
  unpatched =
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
      ${buildNode} ${./runtime.cjs} ${pkgs.nodejs}/lib/node_modules/npm/node_modules/@npmcli/arborist
      rm -rf node_modules/react-email/dist/cli node_modules/.bin .turbo
      rm -rf node_modules/sharp/src/node_modules node_modules/aws-crt/format-check.py
      # Avoid shipping npm and Corepack through patched build-time shebangs.
      find . -type f -perm /111 -exec grep -IlZF '#!${pkgs.nodejs}/bin/node' {} + \
        | xargs -0 -r sed -i '1s|^#!${pkgs.nodejs}/bin/node$|#!${buildNode}|'
      for artifact in apps/remix/build/server/main.js node_modules/prisma/build/index.js \
        node_modules/.prisma/client/index.js packages/prisma/schema.prisma; do
        test -s "$artifact"
      done
    '';
  # CVE-2026-120664: upstream's fix, as platform/security-fixes applies it.
  openssl = assert pkgs.openssl.version == "3.5.10";
    pkgs.openssl.overrideAttrs (old: {
      patches = (old.patches or []) ++ [../../security-fixes/patches/openssl-3.5-CVE-2026-120664.patch];
    });
  opensslReplacements =
    map (output: {
      oldDependency = pkgs.openssl.${output};
      newDependency = openssl.${output};
    })
    pkgs.openssl.outputs;
  inherit
    (import ../../glibc-244.nix {
      inherit pkgs;
      expected = "glibc-2.44-94";
      replacements = opensslReplacements;
    })
    libc
    patch
    ;
  # What the gate may treat as fixed, from the store paths of this build. OpenSSL
  # links the replaced glibc, so the closure holds it under the rewrite's path.
  patched = import ../../image-patched.nix {
    inherit pkgs libc openssl;
    named = pkgs.openssl;
    rewrite = patch;
    replacements = opensslReplacements;
  };
  # Use the original store paths even when another tool also references the
  # same package: each path then gets exactly one replacement. readFile keeps
  # the path's context, so this needs no impure builtins.storePath.
  runtimePath = drv: patch (builtins.readFile (pkgs.writeText "documenso-path" (toString drv)));
  app = runtimePath unpatched;
  runtimePrisma = runtimePath prismaEngines;
  engines = enginePaths runtimePrisma;
  node = "${runtimePath nodeRuntime}/bin/node";
  inputs = [nodeRuntime pkgs.bash pkgs.coreutils pkgs.openssl];
  commands = map runtimePath inputs;
  data = [pkgs.cacert pkgs.freefont_ttf];
  runtime = commands ++ data;
  inventory = paths:
    (pkgs.linkFarm "documenso-runtime-${version}" (lib.imap0 (i: path: {
        name = toString i;
        inherit path;
      })
      paths)).overrideAttrs {
      pname = "documenso-runtime";
      inherit version;
    };
  beforeRewriteRoot = inventory (inputs ++ data ++ [unpatched prismaEngines]);
  runtimeRoot = inventory (runtime ++ [app runtimePrisma]);
  closure = pkgs.closureInfo {rootPaths = [runtimeRoot];};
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
      nativeBuildInputs = [pkgs.openssl pkgs.valkey];
      inherit (engines) PRISMA_QUERY_ENGINE_LIBRARY PRISMA_QUERY_ENGINE_BINARY PRISMA_SCHEMA_ENGINE_BINARY;
    } ''
      paths=${closure}/store-paths
      test "$(grep -E '/[a-z0-9]{32}-glibc-[0-9]' "$paths")" = "${libc}"
      grep -E '/[a-z0-9]{32}-harfbuzz-15[.]2[.]0$' "$paths" >/dev/null
      if grep -E '/[a-z0-9]{32}-(cfitsio|imagemagick|poppler|curl|libssh2|krb5)-' "$paths"; then
        exit 1
      fi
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
      ${node} ${./checks/test_documenso_zod_bounds.cjs} ${app}
      # The local job provider is Terrace's default. Still run the optional queue.
      mkdir queue
      cp ${./check-bullmq.mjs} queue/check.mjs
      ln -s ${app}/node_modules queue/node_modules
      socket=$(mktemp -u /tmp/queue-XXXXXX)
      valkey-server --port 0 --unixsocket "$socket" --save "" --daemonize yes \
        --pidfile "$TMPDIR/valkey.pid" --logfile "$TMPDIR/valkey.log"
      timeout 30 ${node} queue/check.mjs "$socket"
      kill "$(cat "$TMPDIR/valkey.pid")"
      cd ${app}/apps/remix
      # Check the packaged CLI's migration entry without contacting a database.
      export CHECKPOINT_DISABLE=1 PRISMA_HIDE_UPDATE_MESSAGE=1
      timeout 15 ${node} ../../node_modules/prisma/build/index.js migrate deploy --help > "$TMPDIR/prisma-help"
      grep -F -- '--schema' "$TMPDIR/prisma-help" >/dev/null
      timeout 30 ${node} ${./check-runtime.cjs} 3>"$out/receipt.json" >/dev/null
      test -s "$out/receipt.json"
    '';
in {
  inherit beforeRewriteRoot runtimeRoot app contract image revision src version libc patched;
  inherit npmDeps prismaEngines;
  postgresCheck = import ./postgres-check.nix {inherit prismaEngines;};
  inherit (prismaEngines) cargoDeps;
}
