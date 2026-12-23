-- Sign-in audit for the source-built Windmill. Repeated on every server start.
-- postgres owns the schema and table, so neither the server nor a worker job
-- can read, change or remove a row through the shared application role.
\set ON_ERROR_STOP on
SET client_min_messages = warning;
BEGIN;
CREATE SCHEMA IF NOT EXISTS terrace_audit AUTHORIZATION postgres;
CREATE TABLE IF NOT EXISTS terrace_audit.windmill_login (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at timestamptz NOT NULL DEFAULT clock_timestamp(),
  outcome text NOT NULL CHECK (outcome IN ('granted', 'denied')),
  reason text NOT NULL CHECK (length(reason) <= 64),
  email text CHECK (length(email) <= 255),
  subject text NOT NULL CHECK (length(subject) <= 255)
);
\ir login-audit-guard.sql
CREATE INDEX IF NOT EXISTS windmill_login_at ON terrace_audit.windmill_login (at);
REVOKE ALL ON SCHEMA terrace_audit FROM PUBLIC, terrace_windmill, windmill_admin, windmill_user;
REVOKE ALL ON terrace_audit.windmill_login FROM PUBLIC, terrace_windmill, windmill_admin, windmill_user;
GRANT USAGE ON SCHEMA terrace_audit TO terrace_windmill;
GRANT INSERT (outcome, reason, email, subject) ON terrace_audit.windmill_login TO terrace_windmill;
COMMIT;
