# Synthetic accounts and content for staging and sandboxes. Generated setting: CMS_HOST.
umask 077
media=/var/lib/terrace-cms-media
inputs=/var/lib/terrace-environment/inputs
sql() { runuser -u postgres -- psql -XAtq -v ON_ERROR_STOP=1 -d terrace_cms "$@"; }
# Every step may run again after an interrupted release.
if [[ -e $inputs/keycloak.env ]]; then
  terrace-environment-protocol seed
  # The one-use administrator is gone; drop its credential too.
  rm "$inputs/keycloak.env"
fi
# As the CMS's own account: it may already have put a link at either name.
for name in public private; do
  runuser -u terrace_cms -- rm -f "$media/$name.png"
  base64 -d <<<'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGPgUbL4DwACCgFmeGgpMwAAAABJRU5ErkJggg==' | runuser -u terrace_cms -- tee "$media/$name.png" >/dev/null
done
if [[ $(sql -c "select count(*) from posts where slug = 'synthetic-imported-post'") == 0 ]]; then
  {
    echo "insert into media(alt,public,filename,mime_type,filesize,width,height) values ('Synthetic private',false,'private.png','image/png',70,1,1),('Synthetic public',true,'public.png','image/png',70,1,1);"
    sed "s/cms\.terrace\.invalid/$CMS_HOST/g; /^BEGIN;$/d; /^COMMIT;$/d" "$CONTENT_SQL"
  } | sql --single-transaction -f - >/dev/null
fi
for slug in synthetic-lawn-concert synthetic-members-dinner synthetic-open-house; do
  if [[ $(sql -c "select count(*) from events where slug = '$slug'") == 0 ]]; then
    terrace-environment-protocol publish "$slug"
  fi
done
