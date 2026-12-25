CREATE OR REPLACE TRIGGER audit_trigger_truncate AFTER TRUNCATE ON ${table_name}
FOR EACH STATEMENT
${trigger_when}EXECUTE PROCEDURE ${schema_prefix}create_activity()
