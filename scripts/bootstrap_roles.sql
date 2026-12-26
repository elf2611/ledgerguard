-- Cluster-wide PostgreSQL role bootstrap (idempotent, no hardcoded passwords).
-- Usage:
--   psql -h 127.0.0.1 -U postgres -v migrator_pw="$MIGRATOR_PW" -v app_pw="$APP_PW" -f scripts/bootstrap_roles.sql
-- Re-running this script does NOT reset passwords for existing roles.

SELECT set_config('ledgerguard.migrator_pw', :'migrator_pw', false);
SELECT set_config('ledgerguard.app_pw', :'app_pw', false);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'ledgerguard_migrator') THEN
        EXECUTE format(
            'CREATE ROLE ledgerguard_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD %L',
            current_setting('ledgerguard.migrator_pw')
        );
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'ledgerguard_definer') THEN
        CREATE ROLE ledgerguard_definer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'ledgerguard_app') THEN
        EXECUTE format(
            'CREATE ROLE ledgerguard_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD %L',
            current_setting('ledgerguard.app_pw')
        );
    END IF;
END
$$;
