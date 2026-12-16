-- 管理層分組：一個客服核心可管理多個服務，每個服務再包含多個品牌。
-- 可重複執行；不改 tenant_id 隔離邊界，service_id 只負責後台分組。
BEGIN;

CREATE TABLE IF NOT EXISTS services (
    id          SERIAL PRIMARY KEY,
    slug        TEXT UNIQUE NOT NULL CHECK (slug ~ '^[a-z0-9]+(?:-[a-z0-9]+)*$'),
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    is_active   BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO services (slug, name, description)
VALUES ('customer-support', '客服服務', '既有品牌的預設服務群組')
ON CONFLICT (slug) DO NOTHING;

ALTER TABLE tenants
    ADD COLUMN IF NOT EXISTS service_id INT REFERENCES services(id) ON DELETE RESTRICT;

UPDATE tenants
   SET service_id = (SELECT id FROM services WHERE slug = 'customer-support')
 WHERE service_id IS NULL;

ALTER TABLE tenants ALTER COLUMN service_id SET NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tenants_service ON tenants(service_id);

COMMIT;
