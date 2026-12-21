# Exercise the same patched vendor sources as Prisma without a server.
{prismaEngines}:
prismaEngines.overrideAttrs (old: {
  pname = "prisma-postgres-backport-check";
  outputs = ["out"];
  dontBuild = true;
  doCheck = true;
  doInstallCheck = false;
  # cargoSetupPostPatchHook unsets cargoDepsCopy. Capture the patched
  # sources before that hook and run the tests after its lockfile check.
  postPatch =
    old.postPatch
    + ''
      mkdir pg-check
      for crate in postgres-protocol-0.6.8 postgres-types-0.2.9 tokio-postgres-0.7.13; do
        matches=("$cargoDepsCopy"/source-*/"$crate")
        test "''${#matches[@]}" -eq 1
        cp -r "''${matches[0]}" "pg-check/''${crate%-*}"
      done
    '';
  checkPhase = ''
    set -o pipefail
    runHook preCheck
    cd pg-check
    cat > Cargo.toml <<'EOF'
    [workspace]
    members = ["postgres-protocol", "postgres-types", "tokio-postgres"]
    resolver = "2"
    EOF
    # Keep the default runtime graph. Unused adapter features, benchmarks and
    # development dependencies are outside the vendored Prisma lock.
    sed -i '/^\[features\]/,/^\[dependencies\]/c[dependencies]' postgres-types/Cargo.toml
    sed -i '/^postgres-derive =/,$d' postgres-types/Cargo.toml
    sed -i '/^\[lib\]/,/^\[features\]/c[features]' tokio-postgres/Cargo.toml
    sed -i '/^array-impls =/,/^\[dependencies\]/c[dependencies]' tokio-postgres/Cargo.toml
    sed -i '/^\[dev-dependencies\]/,$d' tokio-postgres/Cargo.toml
    sed -i '/^js =/d; /^getrandom =/d' postgres-protocol/Cargo.toml
    cat ${./postgres-protocol-tests.rs} >>postgres-protocol/src/lib.rs
    cat ${./postgres-row-tests.rs} >>tokio-postgres/src/row.rs
    cargo test --offline -j "$NIX_BUILD_CORES" --workspace --lib backport_regression_tests | tee result
    test "$(grep -c '^test .*backport_regression_tests::.* \.\.\. ok$' result)" = 8
    runHook postCheck
  '';
  installPhase = ''
    mkdir "$out"
    cp result "$out/"
  '';
  postInstall = "";
  postFixup = "";
})
