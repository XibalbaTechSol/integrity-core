-- Carry the organizational boundary on a durable subject.
--
-- A subject can belong to a tenant (e.g. jacob-v-universe-org) without that
-- tenant becoming part of its key material: the tenant is metadata the
-- registration envelope signs, not a key or an identifier. NULL means the
-- subject registered outside any tenant, which is why the column is nullable
-- and the index is partial.

ALTER TABLE subjects ADD COLUMN IF NOT EXISTS tenant_id TEXT;

CREATE INDEX IF NOT EXISTS subjects_tenant_idx ON subjects (tenant_id)
    WHERE tenant_id IS NOT NULL;

COMMENT ON COLUMN subjects.tenant_id IS
    'Organizational boundary the subject registered into, signed in the identity.register '
    'envelope. NULL means no tenant was declared.';
