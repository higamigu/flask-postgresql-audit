CREATE OR REPLACE FUNCTION get_pk_values(relid oid, row_data jsonb) RETURNS jsonb AS $$
    DECLARE
        pk_columns text [];
        pk_values jsonb;
    BEGIN
        -- indkey also has the columns that the index only includes, at the end.
        SELECT array_agg(a.attname ORDER BY a.attname) INTO pk_columns
        FROM pg_catalog.pg_index AS i
            JOIN pg_catalog.pg_attribute AS a ON a.attrelid = i.indrelid
                AND a.attnum = ANY(i.indkey[0:i.indnkeyatts - 1])
        WHERE i.indrelid = relid
            AND i.indisprimary;

        IF pk_columns IS NULL THEN
            RETURN '[]'::jsonb;
        END IF;

        SELECT jsonb_agg(row_data->>col) INTO pk_values
        FROM unnest(pk_columns) AS col;

        RETURN pk_values;
    END;
$$ LANGUAGE plpgsql STABLE PARALLEL SAFE;
