# What a move between the official and Nix builds must leave unchanged, in columns that
# both releases share. The rehearsal and terrace-promote read the same list.
RETAINED = {
    'keycloak': {
        'people': 'SELECT id, username, email, enabled FROM user_entity',
        'credentials': 'SELECT id, user_id, secret_data, credential_data FROM credential',
    },
    'documenso': {
        'people': 'SELECT id, email, source, disabled, roles, "twoFactorSecret", "twoFactorBackupCodes" FROM "User"',
        'envelopes': 'SELECT id, status, title, "completedAt" FROM "Envelope"',
        'documents': 'SELECT id, type, data, "initialData" FROM "DocumentData"',
        'migrations': 'SELECT migration_name, checksum FROM _prisma_migrations WHERE finished_at IS NOT NULL',
    },
    'windmill': {
        'people': 'SELECT email, password_hash, login_type, super_admin, disabled, username FROM password',
        'members': "SELECT email, username, is_admin, operator, disabled FROM usr WHERE workspace_id='terrace'",
        'scripts': "SELECT path, hash, content, lock, language FROM script WHERE workspace_id='terrace'",
        # Windmill deletes finished jobs by age, and variables at their end date. The caller says which may go meanwhile.
        'secrets': "SELECT path, value, is_secret FROM variable WHERE workspace_id='terrace' AND (expires_at IS NULL OR expires_at > '@UNTIL@')",
        'expiringSecrets': "SELECT path, value, is_secret FROM variable WHERE workspace_id='terrace' AND expires_at <= '@UNTIL@'",
        'jobs': "SELECT id, result FROM v2_job_completed WHERE completed_at > '@FLOOR@' AND completed_at <= '@CUTOFF@'",
        'expiringJobs': "SELECT id, result FROM v2_job_completed WHERE completed_at <= '@FLOOR@'",
    },
    'vaultwarden': {
        'people': 'SELECT uuid, email, enabled, akey, private_key, public_key FROM users',
        'items': 'SELECT uuid, user_uuid, name, data FROM ciphers',
        'attachments': 'SELECT id, cipher_uuid, file_name, file_size, akey FROM attachments',
        'migrations': 'SELECT version FROM __diesel_schema_migrations',
    },
}
# Must be there only in a database that Windmill has not opened since.
EXPIRING = {'expiringSecrets', 'expiringJobs'}
RETAINED_DATABASES = {'keycloak': 'keycloak', 'documenso': 'terrace_documenso',
                      'windmill': 'terrace_windmill', 'vaultwarden': 'terrace_vaultwarden'}


def bounded(rows, cutoff='', floor='-infinity', until='-infinity'):
    """Jobs finished after `cutoff` are new. Those up to `floor`, and variables that end by `until`, may be deleted."""
    return rows.replace('@CUTOFF@', cutoff).replace('@FLOOR@', floor).replace('@UNTIL@', until)


def digest_query(rows):
    """One-way, ordered witness of a query. Rows are hashed first, so large documents fit."""
    return ("SELECT count(*)||':'||coalesce(md5(string_agg(h, '' ORDER BY h)),'') "
            'FROM (SELECT md5(r::text) AS h FROM (' + rows + ') r) hashed')
