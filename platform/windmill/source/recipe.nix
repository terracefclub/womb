# A Windmill release built from its public source with Terrace's changes. default.nix is the release Terrace runs;
# previous.nix is the one before it, which only tests build.
{
  pin,
  rev,
  npmDepsHash,
  # pkgs: patch: the patch to apply, for a release whose lines around a change differ.
  adaptPatch ? _: patch: patch,
}: let
  nixpkgs = builtins.fetchTree {
    type = "github";
    owner = "nixos";
    repo = "nixpkgs";
    rev = "23bf3288d87fd6d46b0f2ef6e7050b770839f5d6";
    narHash = "sha256-NxW4dvb9hbBje56jymYsBWiG0ychvcbDJknuLDnO7zE=";
  };
  pkgs = import nixpkgs {
    system = "x86_64-linux";
    config = {};
    overlays = [];
  };
  inherit (pin) version cargoHash;
  vendoredCrate = name: version: hash: changes:
    pkgs.applyPatches {
      src = pkgs.fetchurl {
        name = "${name}-${version}.tar.gz";
        url = "https://static.crates.io/crates/${name}/${name}-${version}.crate";
        inherit hash;
      };
      patches = map (change: ./patches + "/${name}-${version}-${change}.patch") changes;
    };
  deno_crypto = vendoredCrate "deno_crypto" "0.273.0" "sha256-2ZMdIjKJYbmpyNO2ZqJzEsHz3cx+p42GEN37yTSsYaA=" ["rand"];
  deno_fs = vendoredCrate "deno_fs" "0.169.0" "sha256-oLCuPFX0r50zETukk1gooumnv8v00wWFM0A7nvMyqWY=" ["rand"];
  deno_io = vendoredCrate "deno_io" "0.169.0" "sha256-uklbbBQdNOSfstvnynRtesBosZYkcHdus0HFkFm3WPY=" ["rand"];
  deno_subprocess_windows = vendoredCrate "deno_subprocess_windows" "0.54.0" "sha256-BNT0UbL5TShH3kiV05ylqiZLkK805y/XndwdDaBaXqA=" ["rand"];
  fetch = vendoredCrate "deno_fetch" "0.283.0" "sha256-IOeS921F4gz28a1GFXu+GgqJWm8J7E2ZsJEREr6OBeM=" ["hickory" "rustls"];
  net = vendoredCrate "deno_net" "0.251.0" "sha256-GboCFS2XjzDi61+NB0s0M2P1PLE2S1wwSzF22pFqBsA=" ["hickory"];
  tls = vendoredCrate "deno_tls" "0.246.0" "sha256-Yin3oARBsqy/f65Y3RS97Q6DXyEmU0Agg0MIJuZA+Z0=" ["rustls"];
  openidconnect = vendoredCrate "openidconnect" "4.1.0" "sha256-3w0Jilk1NnliTUBoJZQBOeKy1VSlK2TJ+xsbxCoR/lw=" ["rsa"];
  src = pkgs.applyPatches {
    name = "source";
    src = pkgs.fetchurl {
      name = "windmill-${rev}.tar.gz";
      url = "https://codeload.github.com/windmill-labs/windmill/tar.gz/${rev}";
      hash = pin.sourceHash;
    };
    patches = map (adaptPatch pkgs) [
      ./patches/backend-candle-1.917.0.patch
      ./patches/aws-both-candidate3.patch
      ./patches/postgres-native-tls-coverage-candidate4.patch
      ./patches/frontend-npm-security-1.917.0.patch
      ./patches/frontend-tar8-from-candidate2.patch
      ./patches/yaml-ng-dual-lock-after-postgres.patch
      ./patches/windmill-tls.patch
      ./patches/windmill-hickory.patch
      ./patches/upgrade-cargo-lock.patch
      ./patches/windmill-rustls.patch
      ./patches/upgrade-rustls-lock.patch
      ./patches/windmill-rand-overrides.patch
      ./patches/windmill-worker-parquet-59.patch
      ./patches/rand-parquet-lock.patch
      ./patches/kit3.patch
      ./patches/upgrade-npm-lock.patch
      ./patches/upgrade-web-tools.patch
      ./patches/upgrade-ui-deps.patch
      ./patches/frontend-npm-security-2026-12.patch
      ./patches/source-keycloak-routes.patch
      ./patches/source-accounts.patch
      ./patches/windmill-rsa.patch
    ];
    postPatch = ''
      mkdir -p backend/vendor frontend/codegen
      cp -R ${deno_crypto} backend/vendor/deno_crypto-0.273.0
      cp -R ${deno_fs} backend/vendor/deno_fs-0.169.0
      cp -R ${deno_io} backend/vendor/deno_io-0.169.0
      cp -R ${deno_subprocess_windows} backend/vendor/deno_subprocess_windows-0.54.0
      cp -R ${fetch} backend/vendor/deno_fetch-0.283.0
      cp -R ${tls} backend/vendor/deno_tls-0.246.0
      cp -R ${net} backend/vendor/deno_net-0.251.0
      cp -R ${openidconnect} backend/vendor/openidconnect-4.1.0
      cp ${./codegen.json} frontend/codegen/package.json
      cp ${./codegen-lock.json} frontend/codegen/package-lock.json
      mkdir -p backend/windmill-api/src/oauth2_oss
      cp ${./keycloak.rs} backend/windmill-api/src/oauth2_oss/terrace_keycloak.rs
      mkdir -p backend/windmill-api/src/users_oss
      cp ${./accounts.rs} backend/windmill-api/src/users_oss/terrace_accounts.rs
    '';
  };
  npmDeps = pkgs.fetchNpmDeps {
    inherit src;
    name = "terrace-windmill-ui-${version}-npm-deps";
    sourceRoot = "source/frontend";
    hash = npmDepsHash;
  };
  codegen = pkgs.buildNpmPackage {
    pname = "windmill-codegen";
    inherit version src;
    sourceRoot = "source/frontend/codegen";
    npmDepsHash = "sha256-1Tu5SDTt4+c+cCsW9NMhb4ZKBzQscVk4zYAdAKTU+44=";
    npmFlags = ["--ignore-scripts"];
    dontNpmBuild = true;
    installPhase = ''
      mkdir -p $out
      cp -r node_modules "$out/"
    '';
  };
  ui = pkgs.windmill.passthru.web-ui.overrideAttrs (_: {
    inherit version src npmDepsHash npmDeps;
    sourceRoot = "source/frontend";
    preBuild = ''
      ln -s ${codegen}/node_modules codegen/node_modules
      substituteInPlace tsconfig.json --replace-fail './.svelte-kit/tsconfig.json' '$app/tsconfig' --replace-fail '["vite/client"]' '["vite/client", "$app/types"]'
      substituteInPlace node_modules/svelte-preprocess/dist/autoProcess.js \
        --replace-fail './transformers/''${name}`' './transformers/''${name}.js`'
      # Kit 3 builds multiple environments from the same resolved config.
      substituteInPlace vite.config.js \
        --replace-fail 'if (ssr ||' "if (this.environment.name !== 'client' ||" \
        --replace-fail 'if (!ssr && patched' "if (this.environment.name === 'client' && patched" \
        --replace-fail 'if (ssr) return' "if (this.environment.name !== 'client') return"
      # Kit 3 expects one named registry. Keep both upstream validators.
      cat >src/params.ts <<'EOF'
      import { isItemPath as itemPath } from './lib/itemPath.ts'
      import { isWorkspaceId as workspaceId } from './lib/utils/workspaceId.ts'
      export const params = { itemPath, workspaceId }
      EOF
      npm run generate-backend-client
      node_modules/.bin/svelte-kit sync
    '';
    # The separately published raw-app editor is not part of this source.
    installPhase = ''
      runHook preInstall
      mkdir -p "$out/share"
      mv build "$out/share/windmill-frontend"
      test -f "$out/share/windmill-frontend/200.html"
      test ! -e "$out/share/windmill-frontend/ui_builder"
      test ! -e "$out/share/windmill-frontend/static/ui_builder"
      runHook postInstall
    '';
    postUnpack = ''
      cp ${src}/openflow.openapi.yaml .
    '';
  });
  features = ["http_trigger" "oauth2" "openidconnect" "postgres_trigger" "python" "quickjs" "run_inline" "sqlx" "static_frontend" "zip"];
  # Cargo metadata evaluates the whole workspace. Qualify Windmill's
  # features so unrelated packages with hidden optional deps stay untouched.
  auditCargo = pkgs.cargo-auditable-cargo-wrapper.override {
    cargo-auditable = pkgs.cargo-auditable.overrideAttrs (old: {
      postPatch =
        (old.postPatch or "")
        + ''
          substituteInPlace cargo-auditable/src/collect_audit_data.rs \
            --replace-fail 'let owned_features: Vec<String> = features.iter().map(|s| s.to_string()).collect();' \
              'let owned_features: Vec<String> = features.iter().map(|s| {
                  if std::env::var("CARGO_PKG_NAME").as_deref() == Ok("windmill") {
                      format!("windmill/{s}")
                  } else {
                      s.to_string()
                  }
              }).collect();'
        '';
    });
  };
  runtime = import ./runtime.nix {inherit pkgs;};
  inherit (import ./libc.nix {inherit pkgs;}) libc patch;
  unpatched = (pkgs.windmill.override {inherit (runtime) openssl;}).overrideAttrs (old: {
    inherit version src cargoHash;
    sourceRoot = "source/backend";
    nativeBuildInputs = [auditCargo] ++ old.nativeBuildInputs;
    cargoBuildFlags = ["-p" "windmill" "--locked"];
    # cargo-auditable also resolves metadata for workspace members.
    cargoBuildFeatures = map (feature: "windmill/${feature}") features;
    cargoCheckFeatures = features;
    env =
      (removeAttrs old.env ["RUSTY_V8_ARCHIVE"])
      // {
        FRONTEND_BUILD_DIR = "${ui}/share/windmill-frontend";
        CARGO_PROFILE_RELEASE_LTO = "false";
        CARGO_PROFILE_RELEASE_DEBUG = "0";
        CARGO_PROFILE_RELEASE_OPT_LEVEL = "1";
      };
    postFixup = ''
      wrapProgram "$out/bin/windmill" \
        --prefix PATH : ${pkgs.lib.makeBinPath [runtime.python312 pkgs.coreutils pkgs.procps]} \
        --set PYTHON_PATH "${runtime.python312}/bin/python3" \
        --set BUN_PATH "${pkgs.bun}/bin/bun" \
        --set FLOCK_PATH "${pkgs.flock}/bin/flock" \
        --set UV_PATH "${pkgs.uv}/bin/uv" \
        --set BASH_PATH "${pkgs.bash}/bin/bash"
    '';
    postPatch =
      builtins.replaceStrings [old.version] [version] old.postPatch
      + ''
        # Cargo records SQLx's MySQL driver in the audit data even though no
        # feature compiles it. The lock drops its old rsa dependency, so drop
        # it here as well. Enabling the driver would then fail to build.
        sed -i '/^rsa = "0.9"$/d' "$cargoDepsCopy"/source-git-*/sqlx-mysql-0.8.6/Cargo.toml
        # Do not return the SPA shell for missing raw-app builder documents.
        substituteInPlace windmill-api/src/static_assets.rs \
          --replace-fail 'if path.starts_with("api/") {' \
          'if path.starts_with("api/") || path.starts_with("ui_builder/") || path.starts_with("static/ui_builder/") || path.starts_with("apps_raw/edit/") || path == "apps_raw/add" {'
      '';
    passthru = old.passthru // {web-ui = ui;};
  });
  app = (patch unpatched) // {inherit (unpatched) src;};
in {
  inherit libc unpatched app ui src npmDeps codegen version rev auditCargo;
  # What the gate may treat as fixed, from the store paths of this build. The
  # closure reaches OpenSSL through the rewrite of a store path, so ask the same way.
  patched = import ../../image-patched.nix {
    inherit (pkgs) lib;
    inherit libc;
    inherit (runtime) openssl;
    rewrite = drv: patch (builtins.storePath (builtins.readFile (pkgs.writeText "windmill-tool-path" (toString drv))));
  };
  inherit (import ./image.nix {inherit pkgs app version rev runtime patch;}) image runtimeRoot;
  beforeRewriteRoot =
    (import ./image.nix {
      inherit pkgs version rev runtime;
      app = unpatched;
      patch = null;
    }).runtimeRoot;
  cargoDeps = unpatched.cargoDeps;
  migrations = pkgs.runCommand "windmill-migrations-${version}" {} ''
    ls ${src}/backend/migrations | sed -n 's/^\([0-9]*\)_.*\.up\.sql$/\1/p' | LC_ALL=C sort >$out
    test "$(tail -n 1 $out)" = ${toString pin.latestMigration}
  '';
  extractor = pkgs.rust-audit-info;
  wasm = pkgs.buildNpmPackage {
    pname = "windmill-frontend-wasm-evidence";
    inherit version src npmDepsHash npmDeps;
    sourceRoot = "source/frontend";
    npmFlags = ["--ignore-scripts"];
    dontNpmBuild = true;
    installPhase = let
      command = "${pkgs.python3}/bin/python3 -B ${./wasm-provenance.py}";
    in ''
      mkdir -p "$out"
      ${command} inventory --lock package-lock.json --node-modules node_modules > "$out/inventory.json"
      ${command} match --lock package-lock.json --inventory "$out/inventory.json" \
        --build "${ui}/share/windmill-frontend" --expect-count 17 > "$out/match.json"
    '';
  };
}
