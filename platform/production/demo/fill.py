"""A few years of a club's data for the demonstration, copied from the rows its browsers made (root, inside the guest).

About 2.7 GB: 1,500 people, 300 posts and 400 pictures, 1,500 signed documents, 60,000 finished jobs with their logs, and
800 vault items of which 400 have a file. The copies are valid for each application; their files are random. Every copy
keeps the columns of its original, so this follows the applications' schemas by itself.
"""
import os
import subprocess
from pathlib import Path

MEDIA = Path("/var/lib/terrace-cms-media")
ATTACHMENTS = Path("/var/lib/vaultwarden/attachments")


def copies(table, count, changes, original, extra=""):
    """INSERT `count` copies of the row that `original` picks. `changes` are SQL pairs; `n` counts the copies."""
    return (f"insert into {table} select r.* from {table} t cross join generate_series(1, {count}) n {extra} "
            f"cross join lateral jsonb_populate_record(t, jsonb_build_object({changes})) r where {original};\n")


def text(kilobytes):
    """Random text as a column `blob`, made for each copy."""
    return f"cross join lateral (select string_agg(md5(n || '-' || i || random()), '') as blob from generate_series(1, {kilobytes * 32}) i) b"


def serial(table):
    return f"nextval(pg_get_serial_sequence('{table}', 'id'))"


SQL = {
    "keycloak": copies("user_entity", 1500, "'id', md5('person' || n)::uuid, 'username', 'person-' || n, 'email', 'person-' || n || '@terrace.invalid', 'email_constraint', 'person-' || n || '@terrace.invalid'", "t.username = 'local-member'")
    + copies("credential", 1500, "'id', md5('credential' || n)::uuid, 'user_id', md5('person' || n)::uuid", "t.id = (select c.id from credential c join user_entity u on u.id = c.user_id where u.username = 'local-member' and c.type = 'password')"),
    "terrace_cms": copies("posts", 300, f"'id', {serial('posts')}, 'slug', 'archive-' || n, 'title', 'Archive ' || n, 'wp_id', 1000000 + n, 'wp_guid', 'https://old.terrace.invalid/?p=' || (1000000 + n), 'published_at', now() - (n + 1) * interval '3 days', 'body_html', '<p>' || blob || '</p>'", "t.slug = 'synthetic-imported-post'", text(5))
    + "insert into media(alt, public, filename, mime_type, filesize, width, height) select 'Archive ' || n, true, 'archive-' || n || '.jpg', 'image/jpeg', 2097152, 1600, 1200 from generate_series(1, 400) n;\n",
    "terrace_documenso": copies('"DocumentMeta"', 1500, "'id', 'archivemeta' || n", 't.id = (select "documentMetaId" from "Envelope" where status = \'COMPLETED\')')
    + copies('"Envelope"', 1500, "'id', 'envelope_archive' || n, 'secondaryId', 'document_' || (1000000 + n), 'documentMetaId', 'archivemeta' || n, 'qrToken', 'qr_archive' || n, 'title', 'Agreement ' || n, 'createdAt', now() - n * interval '1 day'", "t.status = 'COMPLETED'")
    + copies('"DocumentData"', 1500, "'id', 'archivedata' || n, 'data', blob, 'initialData', blob", 't.id = (select "documentDataId" from "EnvelopeItem" order by id limit 1)', text(400))
    + copies('"EnvelopeItem"', 1500, "'id', 'envelope_item_archive' || n, 'envelopeId', 'envelope_archive' || n, 'documentDataId', 'archivedata' || n", 't.id = (select id from "EnvelopeItem" order by id limit 1)')
    + copies('"Recipient"', 1500, f"""'id', {serial('"Recipient"')}, 'envelopeId', 'envelope_archive' || n, 'token', 'archive-token-' || n""", 't.id = (select id from "Recipient" order by id limit 1)')
    + copies('"DocumentAuditLog"', 15000, "'id', 'archivelog' || n, 'envelopeId', 'envelope_archive' || (n % 1500 + 1)", 't.id = (select id from "DocumentAuditLog" order by id limit 1)'),
    # Within the last 7 days, because Windmill deletes older jobs.
    "terrace_windmill": copies("v2_job", 60000, "'id', md5('job' || n)::uuid, 'created_at', now() - n * interval '9 seconds', 'args', jsonb_build_object('text', blob)", "t.id = (select id from v2_job where runnable_path = 'f/sso-rehearsal/roster-proof' limit 1)", text(1))
    + copies("v2_job_completed", 60000, "'id', md5('job' || n)::uuid, 'started_at', now() - n * interval '9 seconds', 'completed_at', now() - n * interval '9 seconds'", "t.id = (select id from v2_job where runnable_path = 'f/sso-rehearsal/roster-proof' limit 1)")
    + copies("job_logs", 60000, "'job_id', md5('job' || n)::uuid, 'created_at', now() - n * interval '9 seconds', 'logs', blob", "t.job_id = (select job_id from job_logs limit 1)", text(4))
    # The heaviest kind of script the club would run: one that holds a large table (about 400 MB) in memory.
    + copies("script", 1, "'hash', 4242424242, 'path', 'f/sso-rehearsal/heavy', 'summary', 'Synthetic large table', 'timeout', 120, 'content', "
             "E'def main():\\n    rows = [{\"id\": i, \"name\": f\"Synthetic {i}\", \"notes\": f\"{i:0200d}\"} for i in range(600000)]\\n    rows.sort(key=lambda row: row[\"name\"])\\n    return {\"rows\": len(rows)}\\n'",
             "t.path = 'f/sso-rehearsal/roster-proof'"),
    # In the trash: every sign-in still downloads and decrypts them, and the browser check finds its own item by name.
    "terrace_vaultwarden": copies("ciphers", 800, "'uuid', md5('item' || n)::uuid, 'deleted_at', now()::timestamp", "t.uuid = (select uuid from ciphers order by uuid limit 1)")
    + copies("attachments", 400, "'id', md5('file' || n), 'cipher_uuid', md5('item' || n)::uuid, 'file_size', 1048576", "t.id = (select id from attachments order by id limit 1)"),
}


def query(database, sql):
    result = subprocess.run(["runuser", "-u", "postgres", "--", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-1", "-d", database, "-f", "-"], input=sql, capture_output=True, text=True, cwd="/")
    if result.returncode:
        raise SystemExit(f"{database}: {result.stderr[-1500:]}")
    return result.stdout.split()


def random_file(path, size, like):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_bytes(os.urandom(size))
    for item in [path.parent, path]:
        if item != MEDIA:
            os.chown(item, like.st_uid, like.st_gid)


def main():
    for database, sql in SQL.items():
        query(database, sql)
    for number in range(1, 401):
        random_file(MEDIA / f"archive-{number}.jpg", 2 << 20, MEDIA.stat())
    for line in query("terrace_vaultwarden", "select cipher_uuid || '/' || id from attachments where file_size = 1048576"):
        random_file(ATTACHMENTS / line, 1 << 20, ATTACHMENTS.stat())
    sizes = {database: int(query("postgres", f"select pg_database_size('{database}') / 1048576")[0]) for database in SQL}
    print(f"Filled: {sizes} MiB of databases, 1200 MiB of files.")


if __name__ == "__main__":
    main()
