CREATE OR REPLACE TRIGGER audit_trigger_delete AFTER DELETE ON ${table_name}
REFERENCING
    OLD TABLE AS old_table
FOR EACH STATEMENT
${trigger_when}EXECUTE PROCEDURE ${schema_prefix}create_activity(${excluded_columns})
