-- M3 (MOM 10 Dec #37): add active, valid_until, and doc_type to kb_documents.
-- create_all() never alters existing tables, so run this idempotent script
-- against the knowledge Postgres database before deploying Phase 4.

ALTER TABLE kb_documents
  ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT true,
  ADD COLUMN IF NOT EXISTS valid_until TIMESTAMPTZ NULL,
  ADD COLUMN IF NOT EXISTS doc_type TEXT NOT NULL DEFAULT 'document';
