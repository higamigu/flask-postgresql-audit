CREATE OR REPLACE FUNCTION ${schema_prefix}create_activity() RETURNS TRIGGER AS $$
-- The columns of the audited table are in scope below, and may have any name.
#variable_conflict use_variable
DECLARE
    excluded_columns text[] := coalesce(TG_ARGV[0]::text[], '{}');
    virtual_columns text[];
    key_columns text[];
    may_contain_json boolean;
    audit_transaction_id bigint;
BEGIN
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

    -- If there is none yet, each statement below adds one for its activities.
    audit_transaction_id := (
        SELECT id
        FROM ${schema_prefix}pga_transaction
        WHERE native_transaction_id = pg_current_xact_id()
            AND issued_at >= (now() AT TIME ZONE 'UTC')
        ORDER BY issued_at DESC
        LIMIT 1
    );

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
        placeholder AS (
            INSERT INTO ${schema_prefix}pga_transaction(
                native_transaction_id, issued_at)
            SELECT pg_current_xact_id(), statement_timestamp() AT TIME ZONE 'UTC'
            WHERE audit_transaction_id IS NULL
                AND EXISTS (SELECT FROM activities)
            RETURNING id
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
            coalesce(audit_transaction_id, (SELECT id FROM placeholder))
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
        placeholder AS (
            INSERT INTO ${schema_prefix}pga_transaction(
                native_transaction_id, issued_at)
            SELECT pg_current_xact_id(), statement_timestamp() AT TIME ZONE 'UTC'
            WHERE audit_transaction_id IS NULL
                AND EXISTS (SELECT FROM activities)
            RETURNING id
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
            coalesce(audit_transaction_id, (SELECT id FROM placeholder))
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
        placeholder AS (
            INSERT INTO ${schema_prefix}pga_transaction(
                native_transaction_id, issued_at)
            SELECT pg_current_xact_id(), statement_timestamp() AT TIME ZONE 'UTC'
            WHERE audit_transaction_id IS NULL
                AND EXISTS (SELECT FROM activities)
            RETURNING id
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
            coalesce(audit_transaction_id, (SELECT id FROM placeholder))
        FROM activities;
    END IF;
    RETURN NULL;
END;
$$
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
-- Without this, the statements are planned again on every call.
SET plan_cache_mode = force_generic_plan
-- The recorded text must not depend on the session that writes.
SET timezone = 'UTC'
SET datestyle = 'ISO, MDY'
SET intervalstyle = 'postgres'
SET bytea_output = 'hex'
SET extra_float_digits = 1;
