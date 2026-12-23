CREATE OR REPLACE FUNCTION ${schema_prefix}audit_columns_to_jsonb(row_data record, table_row anyelement) RETURNS jsonb AS $$
-- Convert a row column by column. If jsonb rejects one, record its text instead.
DECLARE
    column_name name;
    value json;
    item jsonb;
    result jsonb := '{}';
BEGIN
    -- Give the row the type of its table, because EXECUTE cannot access the columns of a
    -- record by name. A cast would check the constraints of domains, and an assignment
    -- also skips dropped columns.
    table_row := row_data;
    FOR column_name IN
        SELECT a.attname
        FROM pg_catalog.pg_attribute AS a
            JOIN pg_catalog.pg_type AS t ON t.typrelid = a.attrelid
        WHERE t.oid = pg_typeof(table_row)
            AND a.attnum > 0
            AND NOT a.attisdropped
    LOOP
        EXECUTE 'SELECT to_json(($1).' || quote_ident(column_name) || ')'
        INTO value
        USING table_row;
        BEGIN
            item := value::jsonb;
        EXCEPTION WHEN data_exception OR program_limit_exceeded THEN
            item := to_jsonb(value::text);
        END;
        result := result || jsonb_build_object(column_name, item);
    END LOOP;
    RETURN result;
END;
$$
LANGUAGE plpgsql
STABLE;
