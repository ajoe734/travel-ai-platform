BEGIN;
DROP TABLE ragflow_document_sync,ragflow_tenant_dataset,context_dependency,context_fact;
DROP FUNCTION IF EXISTS guard_ragflow_document_sync_endpoint();
DROP FUNCTION IF EXISTS guard_ragflow_tenant_dataset_isolation();
DROP FUNCTION IF EXISTS normalize_ragflow_base_url(text);
DROP FUNCTION IF EXISTS ragflow_source_index_allowed(uuid, integer, text);
COMMIT;
