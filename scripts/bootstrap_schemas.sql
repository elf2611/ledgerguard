-- Database-local schema provisioning for LedgerGuard (idempotent).
-- Usage:
--   psql -h 127.0.0.1 -U postgres -d ledgerguard -f scripts/bootstrap_schemas.sql
-- Does NOT modify shared `public` schema permissions.

CREATE SCHEMA IF NOT EXISTS ledgerguard AUTHORIZATION ledgerguard_migrator;
CREATE SCHEMA IF NOT EXISTS ledgerguard_meta AUTHORIZATION ledgerguard_migrator;

REVOKE ALL ON SCHEMA ledgerguard FROM PUBLIC;
REVOKE ALL ON SCHEMA ledgerguard_meta FROM PUBLIC;

GRANT USAGE ON SCHEMA ledgerguard TO ledgerguard_definer;
GRANT USAGE ON SCHEMA ledgerguard TO ledgerguard_app;
