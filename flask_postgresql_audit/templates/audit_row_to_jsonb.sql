CREATE OR REPLACE FUNCTION ${schema_prefix}audit_row_to_jsonb(row_data record, relid oid) RETURNS jsonb AS $$
DECLARE
    result jsonb;
BEGIN
    RETURN to_jsonb(row_data);
EXCEPTION WHEN data_exception OR program_limit_exceeded THEN
    -- A json value that jsonb rejects, such as "\u0000" or 1e999999.
    -- Without format(), because `alembic upgrade --sql` doubles percent signs.
    EXECUTE 'SELECT ' || ${audit_columns_to_jsonb_literal}
        || '($1, NULL::' || relid::regclass || ')'
    INTO result
    USING row_data;
    RETURN result;
END;
$$
LANGUAGE plpgsql
STABLE;
