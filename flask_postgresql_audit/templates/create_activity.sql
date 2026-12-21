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
            SELECT EXISTS (
                SELECT 1
                FROM (
                        SELECT *
                        FROM (
                                SELECT row_to_json(old_table.*)::jsonb AS old_data, row_number() OVER ()
                                FROM old_table
                            ) AS old_table
                            JOIN (
                                SELECT row_to_json(new_table.*)::jsonb AS new_data, row_number() OVER ()
                                FROM new_table
                            ) AS new_table
                            USING(row_number)
                    ) as sub
                WHERE ${schema_prefix}jsonb_subtract(new_data, old_data) - excluded_cols != '{}'::jsonb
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
            ON CONFLICT (native_transaction_id) DO NOTHING
            RETURNING id INTO _transaction_id;

            IF _transaction_id IS NULL THEN
                SELECT id
                INTO _transaction_id
                FROM ${schema_prefix}pga_transaction
                WHERE native_transaction_id = pg_current_xact_id()
                    AND issued_at >= (NOW() AT TIME ZONE 'UTC')
                ORDER BY issued_at DESC
                LIMIT 1;
            END IF;
        END IF;
    END IF;

    IF (TG_OP = 'UPDATE') THEN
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
            ${schema_prefix}get_pk_values(TG_RELID, new_data) AS row_key,
            old_data - excluded_cols AS old_data,
            ${schema_prefix}jsonb_subtract(new_data, old_data) - excluded_cols AS changed_data,
            _transaction_id AS transaction_id
        FROM (
                SELECT *
                FROM (
                        SELECT row_to_json(old_table.*)::jsonb AS old_data, row_number() OVER ()
                        FROM old_table
                    ) AS old_table
                    JOIN (
                        SELECT row_to_json(new_table.*)::jsonb AS new_data, row_number() OVER ()
                        FROM new_table
                    ) AS new_table
                    USING(row_number)
            ) as sub
        WHERE ${schema_prefix}jsonb_subtract(new_data, old_data) - excluded_cols != '{}'::jsonb;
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
SET search_path = pg_catalog, public;