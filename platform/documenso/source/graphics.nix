# Limit the update to the Documenso package set. Rebuild consumers so the
# runtime inventory keeps the exact package versions and source metadata.
final: prev: let
  # CVE-2026-119586 covers SQLite through 3.54.1, and Grype matches the version,
  # not the backport in nixpkgs. Only the runtime's SQLite consumers get 3.55.0;
  # replacing `sqlite` itself would rebuild the whole package set.
  sqliteRuntime = assert prev.sqlite.version == "3.54.1";
    prev.sqlite.overrideAttrs (_: {
      version = "3.55.0";
      src = final.fetchurl {
        url = "https://sqlite.org/2026/sqlite-src-3550000.zip";
        sha256 = "13qsr7imhbdjg9k9l1znj8zz1lxanw84ccxkbl1php5v62rrhci5";
      };
      docsrc = final.fetchurl {
        url = "https://sqlite.org/2026/sqlite-doc-3550000.zip";
        hash = "sha256-9FwzSyqjdXdpQg1qAUTNysuEo9MK/PsRsR/0TGqHuFg=";
      };
      # The nixpkgs patches are 3.54 backports that 3.55.0 includes. 3.55.0
      # still has CVE-2026-154739 and CVE-2026-154740.
      patches = [
        ../../security-fixes/patches/CVE-2026-154739.patch
        ../../security-fixes/patches/CVE-2026-154740.patch
      ];
    });
in {
  documenso = prev.documenso.override {sqlite = sqliteRuntime;};
  nodejs-slim_26 = prev.nodejs-slim_26.override {sqlite = sqliteRuntime;};
  openslide = prev.openslide.override {sqlite = sqliteRuntime;};
  prisma-engines_6 = prev.prisma-engines_6.override {sqlite = sqliteRuntime;};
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
