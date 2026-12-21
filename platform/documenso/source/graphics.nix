# Limit the update to the Documenso package set. Rebuild consumers so the
# runtime inventory keeps the exact package versions and source metadata.
final: prev: {
  harfbuzz = assert prev.harfbuzz.version == "14.5.1";
    prev.harfbuzz.overrideAttrs (_: {
      version = "15.2.0";
      src = final.fetchurl {
        url = "https://github.com/harfbuzz/harfbuzz/releases/download/15.2.0/harfbuzz-15.2.0.tar.xz";
        hash = "sha256-4uxJCQdEODzb59+AjBztqvugape+jcQhH+VGulhfEss=";
      };
    });
  # Sharp only handles images here. PDF rendering uses Documenso's PDF.js
  # and Skia path. Keep libvips away from extra file and URL handlers.
  vips =
    (prev.vips.override {
      # Share the variant used by libtiff. The two libwebp builds have
      # identical basenames, making a dual-root inventory ambiguous.
      libwebp = prev.libwebp.override {tiffSupport = false;};
      cfitsio = null;
      imagemagick = null;
      poppler = null;
    }).overrideAttrs (old: {
      mesonFlags = old.mesonFlags ++ ["-Dcfitsio=disabled" "-Dpoppler=disabled"];
    });
}
