BEGIN;

CREATE OR REPLACE FUNCTION background_provider_embedding_valid(value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
AS $$
DECLARE
    item JSONB;
BEGIN
    IF value IS NULL THEN
        RETURN TRUE;
    END IF;
    IF jsonb_typeof(value) <> 'array' OR jsonb_array_length(value) <> 1024 THEN
        RETURN FALSE;
    END IF;
    FOR item IN SELECT jsonb_array_elements(value) LOOP
        IF jsonb_typeof(item) <> 'number' THEN
            RETURN FALSE;
        END IF;
        IF (item::text)::double precision <> (item::text)::double precision THEN
            RETURN FALSE;
        END IF;
        IF abs((item::text)::double precision) = 'Infinity'::double precision THEN
            RETURN FALSE;
        END IF;
    END LOOP;
    RETURN TRUE;
EXCEPTION WHEN others THEN
    RETURN FALSE;
END $$;

CREATE TABLE IF NOT EXISTS background_provider_jobs (
    id UUID PRIMARY KEY,
    tenant_id INT NOT NULL REFERENCES tenants(id),
    kind TEXT NOT NULL CHECK (kind IN (
        'markdown_import','wordpress_import','qa_import','site60b_import','knowledge_publish'
    )),
    idempotency_key CHAR(64) NOT NULL CHECK (idempotency_key ~ '^[0-9a-f]{64}$'),
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
        'queued','running','retry_wait','succeeded','failed','blocked_manual','cancelled'
    )),
    stage TEXT NOT NULL DEFAULT 'queued' CHECK (stage IN (
        'queued','preparing','embedding','validating','indexing','publishing','finished'
    )),
    request_id UUID NOT NULL,
    created_by_admin_id INT REFERENCES admin_users(id),
    lease_owner UUID,
    lease_token UUID,
    lease_expires_at TIMESTAMPTZ,
    attempt_count INT NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    completed_units INT NOT NULL DEFAULT 0 CHECK (completed_units >= 0),
    total_units INT CHECK (total_units IS NULL OR total_units >= 0),
    next_retry_at TIMESTAMPTZ,
    last_progress_at TIMESTAMPTZ,
    base_version INT CHECK (base_version IS NULL OR base_version >= 0),
    candidate_version INT CHECK (candidate_version IS NULL OR candidate_version >= 0),
    candidate_verified BOOLEAN NOT NULL DEFAULT FALSE,
    candidate_receipt_hash CHAR(64) CHECK (
        candidate_receipt_hash IS NULL OR candidate_receipt_hash ~ '^[0-9a-f]{64}$'
    ),
    reconcile_mode TEXT CHECK (reconcile_mode IS NULL OR reconcile_mode IN (
        'revalidate_without_provider','rebuild_with_new_attempt','publish_verified_candidate'
    )),
    error_code TEXT CHECK (error_code IS NULL OR error_code IN (
        'source_unavailable','invalid_source','provider_timeout','provider_auth',
        'provider_rate_limit','provider_failure','invalid_artifact','lease_lost',
        'publish_conflict','cancelled'
    )),
    retry_reason_code TEXT CHECK (retry_reason_code IS NULL OR retry_reason_code IN (
        'source_unavailable','invalid_source','provider_timeout','provider_auth',
        'provider_rate_limit','provider_failure','invalid_artifact'
    )),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    UNIQUE (id, tenant_id),
    CONSTRAINT background_jobs_progress_check CHECK (
        total_units IS NULL OR completed_units <= total_units
    ),
    CONSTRAINT background_jobs_lease_check CHECK (
        (status='running' AND lease_owner IS NOT NULL AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
        OR (status<>'running' AND lease_owner IS NULL AND lease_token IS NULL AND lease_expires_at IS NULL)
    ),
    CONSTRAINT background_jobs_terminal_check CHECK (
        (status IN ('succeeded','failed','cancelled') AND finished_at IS NOT NULL)
        OR (status NOT IN ('succeeded','failed','cancelled') AND finished_at IS NULL)
    ),
    CONSTRAINT background_jobs_error_check CHECK (
        (status IN ('failed','blocked_manual') AND error_code IS NOT NULL)
        OR (status NOT IN ('failed','blocked_manual') AND error_code IS NULL)
    ),
    CONSTRAINT background_jobs_retry_check CHECK (
        (status='retry_wait' AND next_retry_at IS NOT NULL AND retry_reason_code IS NOT NULL)
        OR (status<>'retry_wait' AND next_retry_at IS NULL AND retry_reason_code IS NULL)
    ),
    CONSTRAINT background_jobs_reconcile_mode_check CHECK (
        reconcile_mode IS NULL OR status='queued'
    ),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version > 0)
);

ALTER TABLE background_provider_jobs
    ADD COLUMN IF NOT EXISTS lease_token UUID,
    ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_progress_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS base_version INT,
    ADD COLUMN IF NOT EXISTS candidate_version INT,
    ADD COLUMN IF NOT EXISTS candidate_verified BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS candidate_receipt_hash CHAR(64),
    ADD COLUMN IF NOT EXISTS reconcile_mode TEXT,
    ADD COLUMN IF NOT EXISTS retry_reason_code TEXT,
    ADD COLUMN IF NOT EXISTS row_version INT NOT NULL DEFAULT 1;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname='background_provider_jobs_id_tenant_unique') THEN
        ALTER TABLE background_provider_jobs
            ADD CONSTRAINT background_provider_jobs_id_tenant_unique UNIQUE(id,tenant_id);
    END IF;
    ALTER TABLE background_provider_jobs DROP CONSTRAINT IF EXISTS background_jobs_progress_check;
    ALTER TABLE background_provider_jobs ADD CONSTRAINT background_jobs_progress_check CHECK (
        total_units IS NULL OR completed_units <= total_units
    );
    ALTER TABLE background_provider_jobs DROP CONSTRAINT IF EXISTS background_jobs_lease_check;
    ALTER TABLE background_provider_jobs ADD CONSTRAINT background_jobs_lease_check CHECK (
        (status='running' AND lease_owner IS NOT NULL AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
        OR (status<>'running' AND lease_owner IS NULL AND lease_token IS NULL AND lease_expires_at IS NULL)
    );
    ALTER TABLE background_provider_jobs DROP CONSTRAINT IF EXISTS background_jobs_terminal_check;
    ALTER TABLE background_provider_jobs ADD CONSTRAINT background_jobs_terminal_check CHECK (
        (status IN ('succeeded','failed','cancelled') AND finished_at IS NOT NULL)
        OR (status NOT IN ('succeeded','failed','cancelled') AND finished_at IS NULL)
    );
    ALTER TABLE background_provider_jobs DROP CONSTRAINT IF EXISTS background_jobs_error_check;
    ALTER TABLE background_provider_jobs ADD CONSTRAINT background_jobs_error_check CHECK (
        (status IN ('failed','blocked_manual') AND error_code IS NOT NULL)
        OR (status NOT IN ('failed','blocked_manual') AND error_code IS NULL)
    );
    ALTER TABLE background_provider_jobs DROP CONSTRAINT IF EXISTS background_jobs_retry_check;
    ALTER TABLE background_provider_jobs ADD CONSTRAINT background_jobs_retry_check CHECK (
        (status='retry_wait' AND next_retry_at IS NOT NULL AND retry_reason_code IS NOT NULL)
        OR (status<>'retry_wait' AND next_retry_at IS NULL AND retry_reason_code IS NULL)
    );
    ALTER TABLE background_provider_jobs DROP CONSTRAINT IF EXISTS background_jobs_reconcile_mode_check;
    ALTER TABLE background_provider_jobs ADD CONSTRAINT background_jobs_reconcile_mode_check CHECK (
        reconcile_mode IS NULL OR status='queued'
    );
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname='background_jobs_retry_reason_code_check') THEN
        ALTER TABLE background_provider_jobs ADD CONSTRAINT background_jobs_retry_reason_code_check CHECK (
            retry_reason_code IS NULL OR retry_reason_code IN (
                'source_unavailable','invalid_source','provider_timeout','provider_auth',
                'provider_rate_limit','provider_failure','invalid_artifact'
            )
        );
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname='background_jobs_candidate_receipt_hash_check') THEN
        ALTER TABLE background_provider_jobs ADD CONSTRAINT background_jobs_candidate_receipt_hash_check CHECK (
            candidate_receipt_hash IS NULL OR candidate_receipt_hash ~ '^[0-9a-f]{64}$'
        );
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS background_provider_job_reconciliations (
    id BIGSERIAL PRIMARY KEY,
    job_id UUID NOT NULL,
    tenant_id INT NOT NULL,
    actor_admin_id INT NOT NULL REFERENCES admin_users(id),
    action TEXT NOT NULL CHECK (action IN (
        'keep_active_discard_candidate','revalidate_candidate',
        'rebuild_candidate','approve_candidate_publish'
    )),
    reason TEXT NOT NULL CHECK (char_length(reason) BETWEEN 1 AND 500),
    expected_row_version INT NOT NULL CHECK(expected_row_version > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY(job_id,tenant_id)
        REFERENCES background_provider_jobs(id,tenant_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_background_jobs_fingerprint
    ON background_provider_jobs(tenant_id, kind, idempotency_key);
CREATE UNIQUE INDEX IF NOT EXISTS uq_background_jobs_request
    ON background_provider_jobs(request_id);
CREATE INDEX IF NOT EXISTS idx_background_jobs_claim
    ON background_provider_jobs(status, created_at) WHERE status='queued';
CREATE INDEX IF NOT EXISTS idx_background_jobs_tenant_time
    ON background_provider_jobs(tenant_id, created_at DESC);

CREATE TABLE IF NOT EXISTS background_provider_job_inputs (
    job_id UUID NOT NULL,
    tenant_id INT NOT NULL,
    source_revision CHAR(64) NOT NULL CHECK (source_revision ~ '^[0-9a-f]{64}$'),
    chunker_version TEXT NOT NULL CHECK (chunker_version ~ '^[A-Za-z0-9._-]{1,64}$'),
    source_payload JSONB NOT NULL CHECK (
        jsonb_typeof(source_payload)='object' AND octet_length(source_payload::text) <= 2097152
    ),
    expected_total INT CHECK (expected_total IS NULL OR expected_total BETWEEN 1 AND 100000),
    chunk_manifest_hash CHAR(64) CHECK (
        chunk_manifest_hash IS NULL OR chunk_manifest_hash ~ '^[0-9a-f]{64}$'
    ),
    manifest_sealed_at TIMESTAMPTZ,
    CONSTRAINT background_inputs_manifest_seal_check CHECK (
        (manifest_sealed_at IS NULL AND chunk_manifest_hash IS NULL)
        OR (manifest_sealed_at IS NOT NULL AND expected_total IS NOT NULL AND chunk_manifest_hash IS NOT NULL)
    ),
    PRIMARY KEY(job_id,tenant_id),
    FOREIGN KEY(job_id,tenant_id)
        REFERENCES background_provider_jobs(id,tenant_id) ON DELETE CASCADE
);

ALTER TABLE background_provider_job_inputs
    ADD COLUMN IF NOT EXISTS expected_total INT,
    ADD COLUMN IF NOT EXISTS chunk_manifest_hash CHAR(64),
    ADD COLUMN IF NOT EXISTS manifest_sealed_at TIMESTAMPTZ;
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname='background_inputs_expected_total_check') THEN
        ALTER TABLE background_provider_job_inputs ADD CONSTRAINT background_inputs_expected_total_check
            CHECK(expected_total IS NULL OR expected_total BETWEEN 1 AND 100000);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname='background_inputs_chunk_manifest_hash_check') THEN
        ALTER TABLE background_provider_job_inputs ADD CONSTRAINT background_inputs_chunk_manifest_hash_check
            CHECK(chunk_manifest_hash IS NULL OR chunk_manifest_hash ~ '^[0-9a-f]{64}$');
    END IF;
    ALTER TABLE background_provider_job_inputs
        DROP CONSTRAINT IF EXISTS background_inputs_manifest_seal_check;
    ALTER TABLE background_provider_job_inputs ADD CONSTRAINT background_inputs_manifest_seal_check CHECK (
        (manifest_sealed_at IS NULL AND chunk_manifest_hash IS NULL)
        OR (manifest_sealed_at IS NOT NULL AND expected_total IS NOT NULL AND chunk_manifest_hash IS NOT NULL)
    );
END $$;

CREATE TABLE IF NOT EXISTS background_provider_job_staging (
    job_id UUID NOT NULL,
    tenant_id INT NOT NULL,
    item_no INT NOT NULL CHECK (item_no >= 0),
    content_text TEXT NOT NULL CHECK (octet_length(content_text) BETWEEN 1 AND 262144),
    content_hash CHAR(64) NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    embedding JSONB CHECK (background_provider_embedding_valid(embedding)),
    embedding_state TEXT NOT NULL DEFAULT 'pending' CHECK (embedding_state IN (
        'pending','event_reserved','artifact_ready','failed','blocked_manual'
    )),
    embedding_event_id UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (job_id, item_no),
    UNIQUE (embedding_event_id),
    FOREIGN KEY (job_id, tenant_id)
        REFERENCES background_provider_jobs(id, tenant_id) ON DELETE CASCADE,
    FOREIGN KEY (embedding_event_id, tenant_id)
        REFERENCES provider_usage_events(id, tenant_id),
    CONSTRAINT background_staging_event_check CHECK (
        (embedding_state='pending' AND embedding_event_id IS NULL AND embedding IS NULL)
        OR (embedding_state='event_reserved' AND embedding_event_id IS NOT NULL AND embedding IS NULL)
        OR (embedding_state='artifact_ready' AND embedding_event_id IS NOT NULL AND embedding IS NOT NULL)
        OR (embedding_state IN ('failed','blocked_manual') AND embedding_event_id IS NOT NULL AND embedding IS NULL)
    )
);

CREATE TABLE IF NOT EXISTS background_provider_job_publications (
    job_id UUID NOT NULL,
    tenant_id INT NOT NULL,
    candidate_receipt_hash CHAR(64) NOT NULL CHECK (
        candidate_receipt_hash ~ '^[0-9a-f]{64}$'
    ),
    base_version INT NOT NULL CHECK (base_version >= 0),
    published_version INT NOT NULL CHECK (published_version > base_version),
    documents_published INT NOT NULL CHECK (documents_published >= 0),
    chunks_published INT NOT NULL CHECK (chunks_published >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(job_id, tenant_id),
    FOREIGN KEY(job_id, tenant_id)
        REFERENCES background_provider_jobs(id, tenant_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS background_provider_job_retention_purge_authorizations (
    job_id UUID NOT NULL,
    tenant_id INT NOT NULL,
    reason_code TEXT NOT NULL CHECK (
        reason_code IN ('retention_ttl','privacy_redaction','admin_cleanup')
    ),
    authorized_by TEXT NOT NULL DEFAULT CURRENT_USER,
    authorized_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(job_id, tenant_id, authorized_at)
);

CREATE OR REPLACE FUNCTION background_provider_retention_purge_safe(
    p_job_id UUID,
    p_tenant_id INT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
AS $$
BEGIN
    RETURN EXISTS (
        SELECT 1
          FROM background_provider_jobs j
         WHERE j.id=p_job_id
           AND j.tenant_id=p_tenant_id
           AND j.status IN ('failed','cancelled')
           AND NOT EXISTS (
               SELECT 1
                 FROM provider_usage_events e
                WHERE e.tenant_id=p_tenant_id
                  AND e.subject_id=p_job_id::text
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM background_provider_job_publications p
                WHERE p.job_id=j.id AND p.tenant_id=j.tenant_id
           )
    );
END $$;

CREATE OR REPLACE FUNCTION background_provider_authorize_retention_purge(
    p_job_id UUID,
    p_tenant_id INT,
    p_reason_code TEXT
)
RETURNS VOID
LANGUAGE plpgsql
AS $$
BEGIN
    IF p_reason_code NOT IN ('retention_ttl','privacy_redaction','admin_cleanup') THEN
        RAISE EXCEPTION 'BACKGROUND_PURGE_REASON_INVALID';
    END IF;
    IF NOT background_provider_retention_purge_safe(p_job_id, p_tenant_id) THEN
        RAISE EXCEPTION 'BACKGROUND_PURGE_JOB_UNSAFE';
    END IF;
    INSERT INTO background_provider_job_retention_purge_authorizations
      (job_id, tenant_id, reason_code)
      VALUES(p_job_id, p_tenant_id, p_reason_code);
    PERFORM set_config('app.background_provider_retention_purge_job_id', p_job_id::text, true);
    PERFORM set_config('app.background_provider_retention_purge_tenant_id', p_tenant_id::text, true);
    PERFORM set_config('app.background_provider_retention_purge_cascade', '', true);
END $$;

REVOKE EXECUTE ON FUNCTION background_provider_authorize_retention_purge(UUID, INT, TEXT)
    FROM PUBLIC;

CREATE OR REPLACE FUNCTION background_provider_retention_purge_authorized(
    p_job_id UUID,
    p_tenant_id INT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
AS $$
BEGIN
    RETURN current_setting('app.background_provider_retention_purge_job_id', true) = p_job_id::text
       AND current_setting('app.background_provider_retention_purge_tenant_id', true) = p_tenant_id::text
       AND current_setting('app.background_provider_retention_purge_cascade', true) = 'true'
       AND NOT EXISTS (
           SELECT 1
             FROM background_provider_jobs j
            WHERE j.id=p_job_id AND j.tenant_id=p_tenant_id
       )
       AND EXISTS (
           SELECT 1
             FROM background_provider_job_retention_purge_authorizations a
            WHERE a.job_id=p_job_id AND a.tenant_id=p_tenant_id
       );
END $$;

CREATE OR REPLACE FUNCTION background_provider_job_retention_purge_guard()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    LOCK TABLE provider_usage_events IN SHARE ROW EXCLUSIVE MODE;
    IF current_setting('app.background_provider_retention_purge_job_id', true) <> OLD.id::text
       OR current_setting('app.background_provider_retention_purge_tenant_id', true) <> OLD.tenant_id::text
       OR NOT EXISTS (
           SELECT 1
             FROM background_provider_job_retention_purge_authorizations a
            WHERE a.job_id=OLD.id AND a.tenant_id=OLD.tenant_id
       )
       OR NOT background_provider_retention_purge_safe(OLD.id, OLD.tenant_id) THEN
        RAISE EXCEPTION 'BACKGROUND_PURGE_JOB_UNSAFE';
    END IF;
    PERFORM set_config('app.background_provider_retention_purge_cascade', 'true', true);
    RETURN OLD;
END $$;

DROP TRIGGER IF EXISTS trg_background_provider_job_retention_purge_guard
    ON background_provider_jobs;
CREATE TRIGGER trg_background_provider_job_retention_purge_guard
    BEFORE DELETE ON background_provider_jobs
    FOR EACH ROW EXECUTE FUNCTION background_provider_job_retention_purge_guard();

CREATE OR REPLACE FUNCTION background_provider_authorize_manifest_seal(
    p_job_id UUID,
    p_tenant_id INT
)
RETURNS VOID
LANGUAGE plpgsql
AS $$
BEGIN
    PERFORM set_config('app.background_provider_manifest_seal_job_id', p_job_id::text, true);
    PERFORM set_config('app.background_provider_manifest_seal_tenant_id', p_tenant_id::text, true);
END $$;

REVOKE EXECUTE ON FUNCTION background_provider_authorize_manifest_seal(UUID, INT)
    FROM PUBLIC;

CREATE OR REPLACE FUNCTION background_provider_manifest_seal_authorized(
    p_job_id UUID,
    p_tenant_id INT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
AS $$
BEGIN
    RETURN current_setting('app.background_provider_manifest_seal_job_id', true) = p_job_id::text
       AND current_setting('app.background_provider_manifest_seal_tenant_id', true) = p_tenant_id::text;
END $$;

CREATE OR REPLACE FUNCTION background_provider_input_seal_guard()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    actual_manifest TEXT;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.expected_total IS NOT NULL OR OLD.manifest_sealed_at IS NOT NULL THEN
            IF NOT background_provider_retention_purge_authorized(OLD.job_id, OLD.tenant_id) THEN
                RAISE EXCEPTION 'BACKGROUND_INPUT_SEALED';
            END IF;
        END IF;
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.manifest_sealed_at IS NOT NULL THEN
        IF (NEW.job_id IS DISTINCT FROM OLD.job_id
            OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
            OR NEW.source_revision IS DISTINCT FROM OLD.source_revision
            OR NEW.chunker_version IS DISTINCT FROM OLD.chunker_version
            OR NEW.source_payload IS DISTINCT FROM OLD.source_payload
            OR NEW.expected_total IS DISTINCT FROM OLD.expected_total
            OR NEW.chunk_manifest_hash IS DISTINCT FROM OLD.chunk_manifest_hash
            OR NEW.manifest_sealed_at IS DISTINCT FROM OLD.manifest_sealed_at) THEN
            RAISE EXCEPTION 'BACKGROUND_INPUT_SEALED';
        END IF;
    END IF;
    IF TG_OP = 'UPDATE'
       AND OLD.manifest_sealed_at IS NULL
       AND OLD.expected_total IS NOT NULL THEN
        IF (NEW.job_id IS NOT DISTINCT FROM OLD.job_id
            AND NEW.tenant_id IS NOT DISTINCT FROM OLD.tenant_id
            AND NEW.source_revision IS NOT DISTINCT FROM OLD.source_revision
            AND NEW.chunker_version IS NOT DISTINCT FROM OLD.chunker_version
            AND NEW.source_payload IS NOT DISTINCT FROM OLD.source_payload
            AND NEW.expected_total IS NOT DISTINCT FROM OLD.expected_total
            AND OLD.chunk_manifest_hash IS NULL
            AND NEW.chunk_manifest_hash IS NOT NULL
            AND NEW.manifest_sealed_at IS NOT NULL) THEN
            IF NOT background_provider_manifest_seal_authorized(OLD.job_id, OLD.tenant_id) THEN
                RAISE EXCEPTION 'BACKGROUND_INPUT_SEAL_UNAUTHORIZED';
            END IF;
            WITH ordered AS (
                SELECT s.item_no,s.content_text,s.content_hash
                  FROM background_provider_job_staging s
                 WHERE s.job_id=OLD.job_id AND s.tenant_id=OLD.tenant_id
                 ORDER BY s.item_no
            ), checked AS (
                SELECT COUNT(*)::int AS row_count,
                       COUNT(*) FILTER (
                           WHERE content_text IS NOT NULL
                             AND content_hash ~ '^[0-9a-f]{64}$'
                             AND content_hash = encode(sha256(convert_to(content_text,'UTF8')), 'hex')
                       )::int AS valid_count,
                       array_agg(item_no ORDER BY item_no) AS item_numbers,
                       '[' || string_agg('[' || item_no::text || ',"' || content_hash || '"]', ',' ORDER BY item_no) || ']' AS payload
                  FROM ordered
            )
            SELECT CASE
                     WHEN row_count=OLD.expected_total
                      AND valid_count=row_count
                      AND item_numbers=ARRAY(SELECT generate_series(0, OLD.expected_total-1))
                     THEN encode(sha256(convert_to(payload,'UTF8')), 'hex')
                   END
              INTO actual_manifest
              FROM checked;
            IF actual_manifest IS NULL OR actual_manifest <> NEW.chunk_manifest_hash THEN
                RAISE EXCEPTION 'BACKGROUND_INPUT_SEAL_MISMATCH';
            END IF;
            RETURN NEW;
        END IF;
        IF (NEW.job_id IS DISTINCT FROM OLD.job_id
            OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
            OR NEW.source_revision IS DISTINCT FROM OLD.source_revision
            OR NEW.chunker_version IS DISTINCT FROM OLD.chunker_version
            OR NEW.source_payload IS DISTINCT FROM OLD.source_payload
            OR NEW.expected_total IS DISTINCT FROM OLD.expected_total
            OR NEW.chunk_manifest_hash IS DISTINCT FROM OLD.chunk_manifest_hash
            OR NEW.manifest_sealed_at IS DISTINCT FROM OLD.manifest_sealed_at) THEN
            RAISE EXCEPTION 'BACKGROUND_INPUT_PLANNED';
        END IF;
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_background_provider_input_seal_guard
    ON background_provider_job_inputs;
CREATE TRIGGER trg_background_provider_input_seal_guard
    BEFORE UPDATE OR DELETE ON background_provider_job_inputs
    FOR EACH ROW EXECUTE FUNCTION background_provider_input_seal_guard();

CREATE OR REPLACE FUNCTION background_provider_staging_seal_guard()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    old_sealed BOOLEAN := FALSE;
    new_sealed BOOLEAN := FALSE;
    new_expected_total INT;
    target_job_id UUID;
    target_tenant_id INT;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF (NEW.job_id IS DISTINCT FROM OLD.job_id
            OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
            OR NEW.item_no IS DISTINCT FROM OLD.item_no
            OR NEW.content_text IS DISTINCT FROM OLD.content_text
            OR NEW.content_hash IS DISTINCT FROM OLD.content_hash) THEN
            RAISE EXCEPTION 'BACKGROUND_STAGING_IMMUTABLE';
        END IF;
    END IF;
    IF TG_OP IN ('UPDATE','DELETE') THEN
        SELECT TRUE INTO old_sealed
          FROM background_provider_job_inputs i
          WHERE i.job_id=OLD.job_id
            AND i.tenant_id=OLD.tenant_id
            AND i.manifest_sealed_at IS NOT NULL
          LIMIT 1;
        old_sealed := COALESCE(old_sealed, FALSE);
    END IF;
    IF TG_OP IN ('INSERT','UPDATE') THEN
        target_job_id := NEW.job_id;
        target_tenant_id := NEW.tenant_id;
        SELECT i.manifest_sealed_at IS NOT NULL, i.expected_total
          INTO new_sealed, new_expected_total
          FROM background_provider_job_inputs i
          WHERE i.job_id=target_job_id
            AND i.tenant_id=target_tenant_id
          LIMIT 1;
        new_sealed := COALESCE(new_sealed, FALSE);
        IF new_expected_total IS NULL
           OR NEW.item_no < 0
           OR NEW.item_no >= new_expected_total THEN
            RAISE EXCEPTION 'BACKGROUND_STAGING_UNPLANNED';
        END IF;
    END IF;
    IF TG_OP = 'INSERT' AND new_sealed THEN
        RAISE EXCEPTION 'BACKGROUND_STAGING_SEALED';
    ELSIF TG_OP = 'DELETE' AND old_sealed THEN
        IF NOT background_provider_retention_purge_authorized(OLD.job_id, OLD.tenant_id) THEN
            RAISE EXCEPTION 'BACKGROUND_STAGING_SEALED';
        END IF;
    ELSIF TG_OP = 'UPDATE' AND (old_sealed OR new_sealed) THEN
        IF (NEW.job_id IS DISTINCT FROM OLD.job_id
            OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
            OR NEW.item_no IS DISTINCT FROM OLD.item_no
            OR NEW.content_text IS DISTINCT FROM OLD.content_text
            OR NEW.content_hash IS DISTINCT FROM OLD.content_hash) THEN
            RAISE EXCEPTION 'BACKGROUND_STAGING_SEALED';
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_background_provider_staging_seal_guard
    ON background_provider_job_staging;
CREATE TRIGGER trg_background_provider_staging_seal_guard
    BEFORE INSERT OR UPDATE OR DELETE ON background_provider_job_staging
    FOR EACH ROW EXECUTE FUNCTION background_provider_staging_seal_guard();

CREATE OR REPLACE FUNCTION background_provider_job_transition_guard()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP <> 'UPDATE' THEN
        RETURN NEW;
    END IF;
    IF (NEW.candidate_verified IS DISTINCT FROM OLD.candidate_verified
        OR NEW.base_version IS DISTINCT FROM OLD.base_version
        OR NEW.candidate_version IS DISTINCT FROM OLD.candidate_version
        OR NEW.candidate_receipt_hash IS DISTINCT FROM OLD.candidate_receipt_hash)
       AND NOT (OLD.status='running' AND OLD.stage='publishing'
                AND NEW.status='succeeded' AND NEW.stage='finished') THEN
        RAISE EXCEPTION 'BACKGROUND_JOB_CANDIDATE_FIELD_MUTATION';
    END IF;
    IF NEW.completed_units < OLD.completed_units THEN
        RAISE EXCEPTION 'BACKGROUND_JOB_PROGRESS_REGRESSION';
    END IF;
    IF OLD.total_units IS NOT NULL AND NEW.total_units IS DISTINCT FROM OLD.total_units THEN
        RAISE EXCEPTION 'BACKGROUND_JOB_TOTAL_IMMUTABLE';
    END IF;
    IF OLD.status = NEW.status AND OLD.stage = NEW.stage THEN
        RETURN NEW;
    END IF;
    IF OLD.status='queued' AND NEW.status='running' AND NEW.stage='preparing' THEN
        RETURN NEW;
    ELSIF OLD.status='queued' AND NEW.status='cancelled' AND NEW.stage='finished' THEN
        RETURN NEW;
    ELSIF OLD.status='running' AND NEW.status='running' AND (
        (OLD.stage='preparing' AND NEW.stage='embedding') OR
        (OLD.stage='embedding' AND NEW.stage='validating') OR
        (OLD.stage='validating' AND NEW.stage='indexing') OR
        (OLD.stage='indexing' AND NEW.stage='publishing')
    ) THEN
        RETURN NEW;
    ELSIF OLD.status='running' AND NEW.status IN ('queued','retry_wait','failed','blocked_manual') THEN
        RETURN NEW;
    ELSIF OLD.status='running' AND OLD.stage='publishing'
          AND NEW.status='succeeded' AND NEW.stage='finished'
          AND NEW.candidate_verified=TRUE
          AND NEW.candidate_receipt_hash IS NOT NULL
          AND NEW.total_units IS NOT NULL AND NEW.completed_units=NEW.total_units
          AND NOT EXISTS (
            SELECT 1 FROM generate_series(0, NEW.total_units - 1) n
            WHERE NOT EXISTS (
              SELECT 1 FROM background_provider_job_staging s
              WHERE s.job_id=NEW.id AND s.tenant_id=NEW.tenant_id
                AND s.item_no=n AND s.embedding_state='artifact_ready'
            )
          ) THEN
        RETURN NEW;
    ELSIF OLD.status='retry_wait' AND NEW.status='queued' AND NEW.stage='queued' THEN
        RETURN NEW;
    ELSIF OLD.status='blocked_manual' AND NEW.status IN ('queued','cancelled') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'BACKGROUND_JOB_ILLEGAL_TRANSITION';
END $$;

DROP TRIGGER IF EXISTS trg_background_provider_job_transition_guard
    ON background_provider_jobs;
CREATE TRIGGER trg_background_provider_job_transition_guard
    BEFORE UPDATE ON background_provider_jobs
    FOR EACH ROW EXECUTE FUNCTION background_provider_job_transition_guard();

COMMIT;
