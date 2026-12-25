CREATE OR REPLACE FUNCTION ${schema_prefix}create_activity() RETURNS TRIGGER AS $$
-- The columns of the audited table are in scope below, and may have any name.
#variable_conflict use_variable
DECLARE
    excluded_columns text[] := coalesce(TG_ARGV[0]::text[], '{}');
    virtual_columns text[];
    key_columns text[];
    may_contain_json boolean;
    context ${schema_prefix}pga_transaction;
    newest ${schema_prefix}pga_transaction;
    audit_transaction_id bigint;
    cached_ref text;
    cached_id bigint;
    cached_ctid tid;
BEGIN
    IF TG_OP <> 'TRUNCATE' THEN
        -- Once per statement, because it is slow for every row. fetch_activity() expects
        -- the same order as get_pk_values().
        key_columns := ARRAY(
            SELECT a.attname::text
            FROM pg_index AS i
                JOIN pg_attribute AS a ON a.attrelid = i.indrelid
                    AND a.attnum = ANY(i.indkey[0:i.indnkeyatts - 1])
            WHERE i.indrelid = TG_RELID
                AND i.indisprimary
            ORDER BY a.attname
        );

        -- Transition tables have no values for virtual generated columns. Only json, json[]
        -- and types that are not built in can contain values that jsonb rejects.
        SELECT
            coalesce(array_agg(a.attname::text) FILTER (WHERE a.attgenerated = 'v'), '{}'),
            coalesce(
                bool_or(a.atttypid IN ('json'::regtype, 'json[]'::regtype)
                    OR a.atttypid >= 16384),
                false)
        INTO virtual_columns, may_contain_json
        FROM pg_attribute AS a
        WHERE a.attrelid = TG_RELID
            AND a.attnum > 0
            AND NOT a.attisdropped;
        excluded_columns := excluded_columns || virtual_columns;
    END IF;

    -- Sessions send these settings. After the transaction they are empty, not NULL.
    context.actor_id := nullif(current_setting('flask_pga.actor_id', true), '');
    context.client_addr := nullif(current_setting('flask_pga.client_addr', true), '');
    context.extra_data := nullif(current_setting('flask_pga.extra_data', true), '')::jsonb;
    context.source := coalesce(
        nullif(current_setting('flask_pga.source', true), ''), 'trigger');

    -- Look up the transaction's latest pga_transaction row by its cached ctid (Tid Scan)
    -- instead of scanning pga_transaction by native_transaction_id, avoiding SIReadLock
    -- conflicts under SERIALIZABLE isolation while rejecting forged settings.
    cached_ref := nullif(current_setting('flask_pga._tx_ref', true), '');
    IF cached_ref ~ '^[0-9]+,\([0-9]+,[0-9]+\)\Z' THEN
        BEGIN
            cached_id := split_part(cached_ref, ',', 1)::bigint;
            cached_ctid := substr(cached_ref, strpos(cached_ref, ',') + 1)::tid;
        EXCEPTION WHEN data_exception THEN
            cached_id := NULL;
            cached_ctid := NULL;
        END;
        IF cached_ctid IS NOT NULL THEN
            SELECT * INTO newest
            FROM ${schema_prefix}pga_transaction AS t
            WHERE t.ctid = cached_ctid;
            IF newest.id IS DISTINCT FROM cached_id
                OR newest.native_transaction_id IS DISTINCT FROM pg_current_xact_id()
            THEN
                newest := NULL;
            END IF;
        END IF;
    ELSIF current_setting('transaction_isolation') <> 'serializable' THEN
        -- Outside SERIALIZABLE, recover rows written before a driver-level RESET ALL
        -- or by an older trigger without scanning pga_transaction under SERIALIZABLE.
        SELECT t.ctid INTO cached_ctid
        FROM ${schema_prefix}pga_transaction AS t
        WHERE t.native_transaction_id = pg_current_xact_id()
            AND t.issued_at >= (now() AT TIME ZONE 'UTC')
        ORDER BY t.id DESC
        LIMIT 1;
        IF cached_ctid IS NOT NULL THEN
            SELECT * INTO newest
            FROM ${schema_prefix}pga_transaction AS t
            WHERE t.ctid = cached_ctid;
            IF newest.id IS NOT NULL THEN
                PERFORM set_config(
                    'flask_pga._tx_ref',
                    newest.id::text || ',' || cached_ctid::text,
                    true
                );
            END IF;
        END IF;
    ELSE
        -- Keep the pga_transaction -> pga_activity lock order under SERIALIZABLE
        -- even when the generic plan for INSERT INTO pga_activity opens it first.
        LOCK TABLE ${schema_prefix}pga_transaction IN ROW EXCLUSIVE MODE;
    END IF;

    IF newest.id IS NOT NULL THEN
        IF newest.source = 'trigger' AND context.source <> 'trigger'
            AND newest.actor_id IS NULL AND newest.client_addr IS NULL
            AND newest.extra_data IS NULL
        THEN
            -- A session has joined a transaction with earlier direct writes.
            UPDATE ${schema_prefix}pga_transaction AS t
            SET actor_id = context.actor_id,
                client_addr = context.client_addr,
                extra_data = context.extra_data,
                source = context.source
            WHERE t.ctid = cached_ctid
                AND t.id = newest.id
            RETURNING t.ctid INTO cached_ctid;
            PERFORM set_config(
                'flask_pga._tx_ref',
                newest.id::text || ',' || cached_ctid::text,
                true
            );
            audit_transaction_id := newest.id;
        ELSIF (newest.source IS DISTINCT FROM 'trigger'
                AND context.source = 'trigger'
                AND context.actor_id IS NULL AND context.client_addr IS NULL
                AND context.extra_data IS NULL)
            -- As text, because the type may have no operator in the search_path.
            OR (newest.actor_id::text IS NOT DISTINCT FROM context.actor_id::text
                AND newest.client_addr IS NOT DISTINCT FROM context.client_addr
                AND newest.extra_data IS NOT DISTINCT FROM context.extra_data)
        THEN
            audit_transaction_id := newest.id;
        END IF;
    END IF;
    -- If this is still NULL, each statement below adds a row for its activities.

    IF TG_OP = 'UPDATE' THEN
        WITH activities AS MATERIALIZED (
            SELECT
                CASE
                    WHEN old_row.row_key IS NULL THEN 'insert'
                    WHEN new_row.row_key IS NULL THEN 'delete'
                    ELSE 'update'
                END AS verb,
                coalesce(new_row.row_key, old_row.row_key) AS row_key,
                coalesce(old_row.data, '{}') AS old_data,
                CASE
                    WHEN old_row.row_key IS NULL THEN new_row.data
                    ELSE coalesce(changes.data, '{}')
                END AS changed_data
            FROM (
                SELECT
                    CASE cardinality(key_columns)
                        WHEN 1 THEN jsonb_build_array(source.data ->> key_columns[1])
                        ELSE (
                            SELECT coalesce(
                                jsonb_agg(source.data ->> key.name ORDER BY key.position), '[]')
                            FROM unnest(key_columns) WITH ORDINALITY AS key(name, position)
                        )
                    END AS row_key,
                    source.data - excluded_columns AS data
                FROM (
                    SELECT CASE
                        WHEN may_contain_json
                            THEN ${schema_prefix}audit_row_to_jsonb(old_table.*, TG_RELID)
                        ELSE to_jsonb(old_table.*)
                    END AS data
                    FROM old_table
                ) AS source
            ) AS old_row
            FULL JOIN (
                SELECT
                    CASE cardinality(key_columns)
                        WHEN 1 THEN jsonb_build_array(source.data ->> key_columns[1])
                        ELSE (
                            SELECT coalesce(
                                jsonb_agg(source.data ->> key.name ORDER BY key.position), '[]')
                            FROM unnest(key_columns) WITH ORDINALITY AS key(name, position)
                        )
                    END AS row_key,
                    source.data - excluded_columns AS data
                FROM (
                    SELECT CASE
                        WHEN may_contain_json
                            THEN ${schema_prefix}audit_row_to_jsonb(new_table.*, TG_RELID)
                        ELSE to_jsonb(new_table.*)
                    END AS data
                    FROM new_table
                ) AS source
            ) AS new_row
                ON new_row.row_key = old_row.row_key
                AND old_row.row_key <> '[]'
            LEFT JOIN LATERAL (
                SELECT jsonb_object_agg(new_value.key, new_value.value) AS data
                FROM jsonb_each(new_row.data) AS new_value
                WHERE new_value.value IS DISTINCT FROM old_row.data -> new_value.key
            ) AS changes
                ON old_row.row_key IS NOT NULL
                AND new_row.row_key IS NOT NULL
            WHERE old_row.row_key IS NULL
                OR new_row.row_key IS NULL
                OR changes.data IS NOT NULL
            ORDER BY CASE
                WHEN new_row.row_key IS NULL THEN 0
                WHEN old_row.row_key IS NULL THEN 2
                ELSE 1
            END
        ),
        added AS (
            INSERT INTO ${schema_prefix}pga_transaction(
                native_transaction_id, issued_at, actor_id, client_addr, extra_data, source)
            SELECT
                pg_current_xact_id(),
                statement_timestamp() AT TIME ZONE 'UTC',
                context.actor_id,
                context.client_addr,
                context.extra_data,
                context.source
            WHERE audit_transaction_id IS NULL
                AND EXISTS (SELECT FROM activities)
            RETURNING id, set_config('flask_pga._tx_ref', id::text || ',' || ctid::text, true)
        )
        INSERT INTO ${schema_prefix}pga_activity(
            schema_name, table_name, relid, issued_at, native_transaction_id,
            verb, row_key, old_data, changed_data, transaction_id)
        SELECT
            TG_TABLE_SCHEMA,
            TG_TABLE_NAME,
            TG_RELID,
            statement_timestamp() AT TIME ZONE 'UTC',
            pg_current_xact_id(),
            activities.verb,
            activities.row_key,
            activities.old_data,
            activities.changed_data,
            coalesce(audit_transaction_id, (SELECT id FROM added))
        FROM activities;
    ELSIF TG_OP = 'INSERT' THEN
        WITH activities AS MATERIALIZED (
            SELECT
                'insert' AS verb,
                changed_row.row_key,
                '{}'::jsonb AS old_data,
                changed_row.data AS changed_data
            FROM (
                SELECT
                    CASE cardinality(key_columns)
                        WHEN 1 THEN jsonb_build_array(source.data ->> key_columns[1])
                        ELSE (
                            SELECT coalesce(
                                jsonb_agg(source.data ->> key.name ORDER BY key.position), '[]')
                            FROM unnest(key_columns) WITH ORDINALITY AS key(name, position)
                        )
                    END AS row_key,
                    source.data - excluded_columns AS data
                FROM (
                    SELECT CASE
                        WHEN may_contain_json
                            THEN ${schema_prefix}audit_row_to_jsonb(new_table.*, TG_RELID)
                        ELSE to_jsonb(new_table.*)
                    END AS data
                    FROM new_table
                ) AS source
            ) AS changed_row
        ),
        added AS (
            INSERT INTO ${schema_prefix}pga_transaction(
                native_transaction_id, issued_at, actor_id, client_addr, extra_data, source)
            SELECT
                pg_current_xact_id(),
                statement_timestamp() AT TIME ZONE 'UTC',
                context.actor_id,
                context.client_addr,
                context.extra_data,
                context.source
            WHERE audit_transaction_id IS NULL
                AND EXISTS (SELECT FROM activities)
            RETURNING id, set_config('flask_pga._tx_ref', id::text || ',' || ctid::text, true)
        )
        INSERT INTO ${schema_prefix}pga_activity(
            schema_name, table_name, relid, issued_at, native_transaction_id,
            verb, row_key, old_data, changed_data, transaction_id)
        SELECT
            TG_TABLE_SCHEMA,
            TG_TABLE_NAME,
            TG_RELID,
            statement_timestamp() AT TIME ZONE 'UTC',
            pg_current_xact_id(),
            activities.verb,
            activities.row_key,
            activities.old_data,
            activities.changed_data,
            coalesce(audit_transaction_id, (SELECT id FROM added))
        FROM activities;
    ELSIF TG_OP = 'DELETE' THEN
        WITH activities AS MATERIALIZED (
            SELECT
                'delete' AS verb,
                changed_row.row_key,
                changed_row.data AS old_data,
                '{}'::jsonb AS changed_data
            FROM (
                SELECT
                    CASE cardinality(key_columns)
                        WHEN 1 THEN jsonb_build_array(source.data ->> key_columns[1])
                        ELSE (
                            SELECT coalesce(
                                jsonb_agg(source.data ->> key.name ORDER BY key.position), '[]')
                            FROM unnest(key_columns) WITH ORDINALITY AS key(name, position)
                        )
                    END AS row_key,
                    source.data - excluded_columns AS data
                FROM (
                    SELECT CASE
                        WHEN may_contain_json
                            THEN ${schema_prefix}audit_row_to_jsonb(old_table.*, TG_RELID)
                        ELSE to_jsonb(old_table.*)
                    END AS data
                    FROM old_table
                ) AS source
            ) AS changed_row
        ),
        added AS (
            INSERT INTO ${schema_prefix}pga_transaction(
                native_transaction_id, issued_at, actor_id, client_addr, extra_data, source)
            SELECT
                pg_current_xact_id(),
                statement_timestamp() AT TIME ZONE 'UTC',
                context.actor_id,
                context.client_addr,
                context.extra_data,
                context.source
            WHERE audit_transaction_id IS NULL
                AND EXISTS (SELECT FROM activities)
            RETURNING id, set_config('flask_pga._tx_ref', id::text || ',' || ctid::text, true)
        )
        INSERT INTO ${schema_prefix}pga_activity(
            schema_name, table_name, relid, issued_at, native_transaction_id,
            verb, row_key, old_data, changed_data, transaction_id)
        SELECT
            TG_TABLE_SCHEMA,
            TG_TABLE_NAME,
            TG_RELID,
            statement_timestamp() AT TIME ZONE 'UTC',
            pg_current_xact_id(),
            activities.verb,
            activities.row_key,
            activities.old_data,
            activities.changed_data,
            coalesce(audit_transaction_id, (SELECT id FROM added))
        FROM activities;
    ELSIF TG_OP = 'TRUNCATE' THEN
        IF audit_transaction_id IS NULL THEN
            INSERT INTO ${schema_prefix}pga_transaction(
                native_transaction_id, issued_at, actor_id, client_addr, extra_data, source)
            VALUES (
                pg_current_xact_id(),
                statement_timestamp() AT TIME ZONE 'UTC',
                context.actor_id,
                context.client_addr,
                context.extra_data,
                context.source
            )
            RETURNING id, ctid INTO audit_transaction_id, cached_ctid;
            PERFORM set_config(
                'flask_pga._tx_ref',
                audit_transaction_id::text || ',' || cached_ctid::text,
                true
            );
        END IF;
        INSERT INTO ${schema_prefix}pga_activity(
            schema_name, table_name, relid, issued_at, native_transaction_id,
            verb, row_key, old_data, changed_data, transaction_id)
        VALUES (
            TG_TABLE_SCHEMA,
            TG_TABLE_NAME,
            TG_RELID,
            statement_timestamp() AT TIME ZONE 'UTC',
            pg_current_xact_id(),
            'truncate',
            '[]'::jsonb,
            '{}'::jsonb,
            '{}'::jsonb,
            audit_transaction_id
        );
    END IF;
    RETURN NULL;
END;
$$
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
-- Without this, the statements are planned again on every call.
SET plan_cache_mode = force_generic_plan
-- Force Tid Scan on ctid lookups (and Index Scan on optional FK checks) even on small tables.
SET enable_seqscan = off
-- The recorded text must not depend on the session that writes.
SET timezone = 'UTC'
SET datestyle = 'ISO, MDY'
SET intervalstyle = 'postgres'
SET bytea_output = 'hex'
SET extra_float_digits = 1;
