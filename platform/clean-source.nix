# A directory as a build input, without what .gitignore ignores below the repository root (__pycache__ the unit
# tests write, node_modules, result links). A clean tree gives the same store path as `${./directory}`.
# tests/platform/test_clean_sources.py refuses a directory copied any other way.
directory:
builtins.path {
  path = directory;
  name = baseNameOf directory;
  filter = path: _type: let
    name = baseNameOf path;
  in
    !(builtins.elem name ["__pycache__" "node_modules" "result"] || builtins.substring 0 7 name == "result-");
}
