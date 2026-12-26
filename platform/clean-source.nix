# A directory as a build input, without the files .gitignore names that can appear inside it: __pycache__ the unit
# tests write, node_modules, result links, and local environment and Pulumi stack files, which can hold secrets. A clean tree gives the same store path as `${./directory}`.
# tests/platform/test_clean_sources.py refuses a directory copied any other way.
directory:
builtins.path {
  path = directory;
  name = baseNameOf directory;
  filter = path: _type: let
    name = baseNameOf path;
    matches = pattern: builtins.match pattern name != null;
  in
    !(builtins.elem name ["__pycache__" "node_modules" "result" ".pulumi"]
      || matches "result-.*"
      || matches "Pulumi[.].+[.]yaml"
      || matches "[.]env([.].*)?" && name != ".env.example");
}
