-- Administrative sequence provisioning for webhook AES-256-GCM key rotation (idempotent).
-- Usage:
--   psql -h 127.0.0.1 -U postgres -d ledgerguard -v kid="k2" -f scripts/provision_webhook_key_seq.sql
-- Verifies existing sequence configuration rather than silently accepting misconfigured sequences.

SELECT set_config('ledgerguard.provision_kid', :'kid', false);

DO $$
DECLARE
    v_kid TEXT := current_setting('ledgerguard.provision_kid');
    v_seq_name TEXT;
    v_rec RECORD;
BEGIN
    IF v_kid !~ '^[a-z0-9_]{1,32}$' THEN
        RAISE EXCEPTION 'Invalid key ID format: %', v_kid USING ERRCODE = '22023';
    END IF;

    v_seq_name := 'webhook_key_usage_seq_' || v_kid;

    SELECT max_value, cycle, cache_size, increment_by, sequenceowner
    INTO v_rec
    FROM pg_catalog.pg_sequences
    WHERE schemaname = 'ledgerguard' AND sequencename = v_seq_name;

    IF NOT FOUND THEN
        EXECUTE format(
            'CREATE SEQUENCE ledgerguard.%I AS BIGINT START WITH 1 INCREMENT BY 1 MAXVALUE 1000000 NO CYCLE CACHE 1',
            v_seq_name
        );
        EXECUTE format('ALTER SEQUENCE ledgerguard.%I OWNER TO ledgerguard_migrator', v_seq_name);
    ELSE
        IF v_rec.max_value <> 1000000
           OR v_rec.cycle IS DISTINCT FROM false
           OR v_rec.cache_size <> 1
           OR v_rec.increment_by <> 1
           OR v_rec.sequenceowner <> 'ledgerguard_migrator' THEN
            RAISE EXCEPTION 'Existing sequence ledgerguard.% has invalid configuration: %',
                v_seq_name, v_rec;
        END IF;
    END IF;

    EXECUTE format('REVOKE ALL ON SEQUENCE ledgerguard.%I FROM PUBLIC', v_seq_name);
    EXECUTE format('GRANT USAGE ON SEQUENCE ledgerguard.%I TO ledgerguard_app', v_seq_name);
END
$$;
