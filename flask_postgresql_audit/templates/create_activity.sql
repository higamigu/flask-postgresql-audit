CREATE OR REPLACE FUNCTION ${schema_prefix}create_activity() RETURNS TRIGGER AS $$
DECLARE
    audit_row ${schema_prefix}pga_activity;
    excluded_cols text[] = ARRAY[]::text[];
    _transaction_id BIGINT;
    _has_rows BOOLEAN := FALSE;
BEGIN
    _transaction_id := (
        SELECT id
        FROM ${schema_prefix}pga_transaction
        WHERE native_transaction_id = pg_current_xact_id()
            AND issued_at >= (NOW() AT TIME ZONE 'UTC')
        ORDER BY issued_at DESC
        LIMIT 1
    );

    IF TG_ARGV[0] IS NOT NULL THEN
        excluded_cols = TG_ARGV[0]::text[];
    END IF;

    IF _transaction_id IS NULL THEN
        IF TG_OP = 'UPDATE' THEN
            WITH old_rows AS (
                SELECT src.data AS old_data,
                       ${schema_prefix}get_pk_values(TG_RELID, src.data) AS row_key
                FROM (
                    SELECT row_to_json(old_table.*)::jsonb AS data
                    FROM old_table
                ) AS src
            ),
            new_rows AS (
                SELECT src.data AS new_data,
                       ${schema_prefix}get_pk_values(TG_RELID, src.data) AS row_key
                FROM (
                    SELECT row_to_json(new_table.*)::jsonb AS data
                    FROM new_table
                ) AS src
            ),
            paired AS (
                SELECT old_rows.row_key AS old_row_key,
                       old_rows.old_data,
                       new_rows.row_key AS new_row_key,
                       new_rows.new_data
                FROM old_rows
                FULL OUTER JOIN new_rows
                    ON old_rows.row_key = new_rows.row_key
                    AND old_rows.row_key <> '[]'::jsonb
            )
            -- Keep this predicate in sync with the activities filter below.
            SELECT EXISTS (
                SELECT 1
                FROM paired
                WHERE old_row_key IS NULL
                    OR new_row_key IS NULL
                    OR EXISTS (
                        SELECT 1
                        FROM jsonb_each(new_data) AS n
                        WHERE n.value IS DISTINCT FROM (old_data -> n.key)
                            AND NOT (n.key = ANY(excluded_cols))
                    )
            ) INTO _has_rows;
        ELSIF TG_OP = 'INSERT' THEN
            SELECT EXISTS (SELECT 1 FROM new_table) INTO _has_rows;
        ELSE
            SELECT EXISTS (SELECT 1 FROM old_table) INTO _has_rows;
        END IF;

        IF _has_rows THEN
            INSERT INTO ${schema_prefix}pga_transaction(
                native_transaction_id, issued_at, client_addr, actor_id)
            VALUES (
                pg_current_xact_id(),
                statement_timestamp() AT TIME ZONE 'UTC',
                NULL,
                NULL)
            RETURNING id INTO _transaction_id;
        END IF;
    END IF;

    IF (TG_OP = 'UPDATE') THEN
        WITH old_rows AS (
            SELECT src.data AS old_data,
                   ${schema_prefix}get_pk_values(TG_RELID, src.data) AS row_key
            FROM (
                SELECT row_to_json(old_table.*)::jsonb AS data
                FROM old_table
            ) AS src
        ),
        new_rows AS (
            SELECT src.data AS new_data,
                   ${schema_prefix}get_pk_values(TG_RELID, src.data) AS row_key
            FROM (
                SELECT row_to_json(new_table.*)::jsonb AS data
                FROM new_table
            ) AS src
        ),
        paired AS (
            SELECT old_rows.row_key AS old_row_key,
                   old_rows.old_data,
                   new_rows.row_key AS new_row_key,
                   new_rows.new_data
            FROM old_rows
            FULL OUTER JOIN new_rows
                ON old_rows.row_key = new_rows.row_key
                AND old_rows.row_key <> '[]'::jsonb
        ),
        activities AS (
            SELECT
                CASE
                    WHEN old_row_key IS NULL THEN 'insert'
                    WHEN new_row_key IS NULL THEN 'delete'
                    ELSE 'update'
                END AS verb,
                CASE
                    WHEN new_row_key IS NULL THEN old_row_key
                    ELSE new_row_key
                END AS row_key,
                CASE
                    WHEN old_row_key IS NULL THEN '{}'::jsonb
                    ELSE old_data - excluded_cols
                END AS old_data,
                CASE
                    WHEN old_row_key IS NULL THEN new_data - excluded_cols
                    WHEN new_row_key IS NULL THEN '{}'::jsonb
                    ELSE COALESCE(
                        (
                            SELECT jsonb_object_agg(n.key, n.value)
                            FROM jsonb_each(new_data) AS n
                            WHERE n.value IS DISTINCT FROM (old_data -> n.key)
                        ),
                        '{}'::jsonb
                    ) - excluded_cols
                END AS changed_data
            FROM paired
            -- Keep this predicate in sync with the _has_rows check above.
            WHERE old_row_key IS NULL
                OR new_row_key IS NULL
                OR EXISTS (
                    SELECT 1
                    FROM jsonb_each(new_data) AS n
                    WHERE n.value IS DISTINCT FROM (old_data -> n.key)
                        AND NOT (n.key = ANY(excluded_cols))
                )
        )
        INSERT INTO ${schema_prefix}pga_activity(
            id, schema_name, table_name, relid, issued_at, native_transaction_id,
            verb, row_key, old_data, changed_data, transaction_id)
        SELECT
            nextval(${activity_id_seq_literal}) as id,
            TG_TABLE_SCHEMA::text AS schema_name,
            TG_TABLE_NAME::text AS table_name,
            TG_RELID AS relid,
            statement_timestamp() AT TIME ZONE 'UTC' AS issued_at,
            pg_current_xact_id() AS native_transaction_id,
            activities.verb,
            activities.row_key,
            activities.old_data,
            activities.changed_data,
            _transaction_id AS transaction_id
        FROM activities
        ORDER BY CASE activities.verb
            WHEN 'delete' THEN 0
            WHEN 'update' THEN 1
            ELSE 2
        END;
    ELSIF (TG_OP = 'INSERT') THEN
        INSERT INTO ${schema_prefix}pga_activity(
            id, schema_name, table_name, relid, issued_at, native_transaction_id,
            verb, row_key, old_data, changed_data, transaction_id)
        SELECT
            nextval(${activity_id_seq_literal}) as id,
            TG_TABLE_SCHEMA::text AS schema_name,
            TG_TABLE_NAME::text AS table_name,
            TG_RELID AS relid,
            statement_timestamp() AT TIME ZONE 'UTC' AS issued_at,
            pg_current_xact_id() AS native_transaction_id,
            LOWER(TG_OP) AS verb,
            ${schema_prefix}get_pk_values(TG_RELID, to_jsonb(new_table)) AS row_key,
            '{}'::jsonb AS old_data,
            row_to_json(new_table.*)::jsonb - excluded_cols AS changed_data,
            _transaction_id AS transaction_id
        FROM new_table;
    ELSEIF TG_OP = 'DELETE' THEN
        INSERT INTO ${schema_prefix}pga_activity(
            id, schema_name, table_name, relid, issued_at, native_transaction_id,
            verb, row_key, old_data, changed_data, transaction_id)
        SELECT
            nextval(${activity_id_seq_literal}) as id,
            TG_TABLE_SCHEMA::text AS schema_name,
            TG_TABLE_NAME::text AS table_name,
            TG_RELID AS relid,
            statement_timestamp() AT TIME ZONE 'UTC' AS issued_at,
            pg_current_xact_id() AS native_transaction_id,
            LOWER(TG_OP) AS verb,
            ${schema_prefix}get_pk_values(TG_RELID, to_jsonb(old_table)) AS row_key,
            row_to_json(old_table.*)::jsonb - excluded_cols AS old_data,
            '{}'::jsonb AS changed_data,
            _transaction_id AS transaction_id
        FROM old_table;
    END IF;
    RETURN NULL;
END;
$$
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp;