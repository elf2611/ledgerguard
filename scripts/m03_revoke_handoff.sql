-- Revoke temporary M0.3 ownership handoff privileges (run by admin immediately AFTER 002 migration).
REVOKE CREATE ON SCHEMA ledgerguard FROM ledgerguard_definer;
REVOKE ledgerguard_definer FROM ledgerguard_migrator;
