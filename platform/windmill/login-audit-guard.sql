-- Continue only when postgres owns the audit schema and table. The application
-- role owns the database, so a worker job could have created these names first,
-- with a trigger or rule that would run as postgres. Include this inside the
-- transaction that uses the table. A passing check cannot be undone by a job.
DO $$ BEGIN
  IF (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = 'terrace_audit' AND c.relname = 'windmill_login' AND c.relkind = 'r'
      AND pg_get_userbyid(n.nspowner) = 'postgres' AND pg_get_userbyid(c.relowner) = 'postgres'
      AND NOT c.relhastriggers AND NOT c.relhasrules) <> 1 THEN
    RAISE EXCEPTION 'Windmill sign-in audit ownership rejected';
  END IF;
END $$;
