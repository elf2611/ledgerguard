-- Temporary M0.3 ownership handoff grant (run by admin immediately BEFORE 002 migration).
GRANT ledgerguard_definer TO ledgerguard_migrator;
GRANT CREATE ON SCHEMA ledgerguard TO ledgerguard_definer;
