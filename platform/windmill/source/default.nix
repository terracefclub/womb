import ./recipe.nix {
  pin = builtins.fromJSON (builtins.readFile ./release.json);
  rev = "e7fdc4a6f7c4afaa993f59f17353252bf4b647e3";
  npmDepsHash = "sha256-zp/8QB+SvUiaor3LEDq1cdvquwCr4zGCM+jVQIPKUVQ=";
}
