# Windmill 1.914.0 with the changes of the current release: the "before" side of the update that platform/production-demo
# proves. Never deployed. Move it forward with each new release.
import ./recipe.nix {
  pin = {
    version = "1.914.0";
    sourceHash = "sha256-oW7RnbkU4a9o+6KH0O3Eycis0nyNoN5p9qSIjzBZyso=";
    cargoHash = "sha256-moFcW7S37dXw6A5raj2pbVetEdsdf1BoG2YLZ8SG4EY=";
    latestMigration = 20261216223540;
  };
  rev = "cd71f614802cd6d56f415303e236c3be2fccc064";
  npmDepsHash = "sha256-ocqVl480KmE2YX9E+NrEOl8pdz6duRNILv8p2Twi10I=";
  # The patches name the release and the checksum of its lock file; two of the files they touch came later.
  adaptPatch = pkgs: patch:
    pkgs.runCommand (baseNameOf patch) {nativeBuildInputs = [pkgs.patchutils];} ''
      sed 's/1\.917\.0/1.914.0/g; s/43e7eabd7bc4da18c621ff9b7b3c6709f373bc4894616cdc37a72d4cf98b5e88/b0f73270c90b44a606fe795a9343b4dcdde2ba004e100a2657480afc6c70dfd7/' ${patch}${pkgs.lib.optionalString (baseNameOf patch == "kit3.patch") " | filterdiff -p1 -x 'frontend/src/lib/components/home/HomeConnectDrawer.svelte' -x 'frontend/src/routes/(root)/(logged)/mcp/+page.svelte'"} >$out
    '';
}
