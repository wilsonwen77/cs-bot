BEGIN;

-- Enables a database-enforced same-tenant conversation reference.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname='conversations_id_tenant_unique') THEN
        ALTER TABLE conversations
            ADD CONSTRAINT conversations_id_tenant_unique UNIQUE (id, tenant_id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS provider_usage_events (
    id UUID PRIMARY KEY,
    request_id UUID NOT NULL,
    parent_event_id UUID,
    tenant_id INT NOT NULL REFERENCES tenants(id),
    conversation_id BIGINT,
    subject_kind TEXT CHECK (subject_kind IN (
        'customer_chat','admin_preview','import','knowledge_publish','cache'
    )),
    subject_id TEXT CHECK (subject_id IS NULL OR subject_id ~ '^([0-9a-f]{64}|[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})$'),
    operation TEXT NOT NULL CHECK (operation IN (
        'llm_main','llm_chitchat','llm_rewrite','embedding_search',
        'embedding_cache_lookup','embedding_cache_store','embedding_import',
        'embedding_publish','rerank_search'
    )),
    provider TEXT NOT NULL CHECK (provider ~ '^[A-Za-z0-9._:/-]{1,128}$'),
    requested_model TEXT CHECK (requested_model IS NULL OR requested_model ~ '^[A-Za-z0-9._:/-]{1,128}$'),
    actual_model TEXT CHECK (actual_model IS NULL OR actual_model ~ '^[A-Za-z0-9._:/-]{1,128}$'),
    dispatch_status TEXT NOT NULL DEFAULT 'not_dispatched'
        CHECK (dispatch_status IN ('not_dispatched','dispatched','unknown')),
    cache_hit BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','succeeded','failed','abandoned')),
    input_tokens BIGINT CHECK (input_tokens >= 0),
    output_tokens BIGINT CHECK (output_tokens >= 0),
    cached_input_tokens BIGINT CHECK (cached_input_tokens >= 0),
    reasoning_tokens BIGINT CHECK (reasoning_tokens >= 0),
    usage_state TEXT NOT NULL DEFAULT 'unknown'
        CHECK (usage_state IN ('unknown','reported','not_reported','not_applicable')),
    latency_ms INT CHECK (latency_ms >= 0),
    finish_reason TEXT CHECK (finish_reason IN ('stop','length','content_filter','tool_calls','unknown')),
    error_code TEXT CHECK (error_code IN (
        'timeout','auth','rate_limit','provider_4xx','provider_5xx',
        'invalid_response','network','cancelled'
    )),
    provider_request_id_hash CHAR(64),
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    UNIQUE (id, tenant_id),
    FOREIGN KEY (conversation_id, tenant_id)
        REFERENCES conversations(id, tenant_id),
    CONSTRAINT provider_usage_parent_tenant_fk FOREIGN KEY (parent_event_id, tenant_id)
        REFERENCES provider_usage_events(id, tenant_id),
    CONSTRAINT provider_usage_subject_pair_check CHECK (
      (subject_kind IS NULL AND subject_id IS NULL AND conversation_id IS NULL)
      OR (subject_kind='customer_chat' AND subject_id IS NULL AND conversation_id IS NOT NULL)
      OR (subject_kind IN ('admin_preview','import','knowledge_publish','cache') AND subject_id IS NOT NULL AND conversation_id IS NULL)
    ),
    CHECK (
      (usage_state='reported' AND (input_tokens IS NOT NULL OR output_tokens IS NOT NULL
        OR cached_input_tokens IS NOT NULL OR reasoning_tokens IS NOT NULL))
      OR (usage_state<>'reported' AND input_tokens IS NULL AND output_tokens IS NULL
        AND cached_input_tokens IS NULL AND reasoning_tokens IS NULL)
    ),
    CONSTRAINT provider_usage_state_machine_check CHECK (
      (status='succeeded' AND (
        (cache_hit=TRUE AND dispatch_status='not_dispatched' AND usage_state='not_applicable')
        OR (cache_hit=FALSE AND dispatch_status='dispatched' AND usage_state IN ('reported','not_reported'))
      ) AND finished_at IS NOT NULL AND error_code IS NULL)
      OR (status='failed' AND cache_hit=FALSE AND dispatch_status='dispatched'
          AND usage_state='unknown' AND finished_at IS NOT NULL AND error_code IS NOT NULL)
      OR (status='pending' AND (
            (cache_hit=TRUE AND dispatch_status='not_dispatched')
            OR (cache_hit=FALSE AND dispatch_status IN ('not_dispatched','dispatched'))
          ) AND usage_state='unknown' AND finished_at IS NULL AND error_code IS NULL)
      OR (status='abandoned' AND usage_state='unknown' AND finished_at IS NOT NULL AND error_code IS NULL)
    )
);

-- Upgrade the same schema safely if an earlier task run created the table first.
DO $$ BEGIN
    ALTER TABLE provider_usage_events
        DROP CONSTRAINT IF EXISTS provider_usage_events_parent_event_id_fkey;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname='provider_usage_events_id_tenant_unique') THEN
        ALTER TABLE provider_usage_events
            ADD CONSTRAINT provider_usage_events_id_tenant_unique UNIQUE(id,tenant_id);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname='provider_usage_parent_tenant_fk') THEN
        ALTER TABLE provider_usage_events
            ADD CONSTRAINT provider_usage_parent_tenant_fk
            FOREIGN KEY(parent_event_id,tenant_id)
            REFERENCES provider_usage_events(id,tenant_id);
    END IF;
END $$;

ALTER TABLE provider_usage_events
    ADD COLUMN IF NOT EXISTS dispatch_status TEXT NOT NULL DEFAULT 'not_dispatched',
    ADD COLUMN IF NOT EXISTS usage_state TEXT NOT NULL DEFAULT 'unknown';
DO $$ BEGIN
    ALTER TABLE provider_usage_events DROP CONSTRAINT IF EXISTS provider_usage_events_error_code_check;
    ALTER TABLE provider_usage_events DROP CONSTRAINT IF EXISTS provider_usage_error_code_check;
    ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_error_code_check
        CHECK(error_code IS NULL OR error_code IN (
          'timeout','auth','rate_limit','provider_4xx','provider_5xx',
          'invalid_response','network','cancelled'
        ));
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema=current_schema() AND table_name='provider_usage_events'
                 AND column_name='provider_called') THEN
        COMMENT ON COLUMN provider_usage_events.provider_called IS
            'Deprecated pre-integration column; use dispatch_status. It is never read or written by usage_ledger.py.';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='provider_usage_dispatch_status_check') THEN
        ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_dispatch_status_check
            CHECK(dispatch_status IN ('not_dispatched','dispatched','unknown'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='provider_usage_usage_state_check') THEN
        ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_usage_state_check
            CHECK(usage_state IN ('unknown','reported','not_reported','not_applicable'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='provider_usage_token_state_check') THEN
        ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_token_state_check CHECK (
          (usage_state='reported' AND (input_tokens IS NOT NULL OR output_tokens IS NOT NULL
            OR cached_input_tokens IS NOT NULL OR reasoning_tokens IS NOT NULL))
          OR (usage_state<>'reported' AND input_tokens IS NULL AND output_tokens IS NULL
            AND cached_input_tokens IS NULL AND reasoning_tokens IS NULL)
        );
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='provider_usage_subject_id_safe_check') THEN
        ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_subject_id_safe_check
            CHECK(subject_id IS NULL OR subject_id ~ '^([0-9a-f]{64}|[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})$');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='provider_usage_provider_safe_check') THEN
        ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_provider_safe_check
            CHECK(provider ~ '^[A-Za-z0-9._:/-]{1,128}$');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='provider_usage_requested_model_safe_check') THEN
        ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_requested_model_safe_check
            CHECK(requested_model IS NULL OR requested_model ~ '^[A-Za-z0-9._:/-]{1,128}$');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='provider_usage_actual_model_safe_check') THEN
        ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_actual_model_safe_check
            CHECK(actual_model IS NULL OR actual_model ~ '^[A-Za-z0-9._:/-]{1,128}$');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='provider_usage_subject_kind_check') THEN
        ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_subject_kind_check
            CHECK(subject_kind IS NULL OR subject_kind IN ('customer_chat','admin_preview','import','knowledge_publish','cache'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='provider_usage_subject_pair_check') THEN
        ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_subject_pair_check CHECK (
          (subject_kind IS NULL AND subject_id IS NULL AND conversation_id IS NULL)
          OR (subject_kind='customer_chat' AND subject_id IS NULL AND conversation_id IS NOT NULL)
          OR (subject_kind IN ('admin_preview','import','knowledge_publish','cache') AND subject_id IS NOT NULL AND conversation_id IS NULL)
        );
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='provider_usage_finish_reason_check') THEN
        ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_finish_reason_check
            CHECK(finish_reason IS NULL OR finish_reason IN ('stop','length','content_filter','tool_calls','unknown'));
    END IF;
    ALTER TABLE provider_usage_events DROP CONSTRAINT IF EXISTS provider_usage_state_machine_check;
    ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_state_machine_check CHECK (
          (status='succeeded' AND (
            (cache_hit=TRUE AND dispatch_status='not_dispatched' AND usage_state='not_applicable')
            OR (cache_hit=FALSE AND dispatch_status='dispatched' AND usage_state IN ('reported','not_reported'))
          ) AND finished_at IS NOT NULL AND error_code IS NULL)
          OR (status='failed' AND cache_hit=FALSE AND dispatch_status='dispatched'
              AND usage_state='unknown' AND finished_at IS NOT NULL AND error_code IS NOT NULL)
          OR (status='pending' AND (
                (cache_hit=TRUE AND dispatch_status='not_dispatched')
                OR (cache_hit=FALSE AND dispatch_status IN ('not_dispatched','dispatched'))
              ) AND usage_state='unknown' AND finished_at IS NULL AND error_code IS NULL)
          OR (status='abandoned' AND usage_state='unknown' AND finished_at IS NOT NULL AND error_code IS NULL)
        );
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='provider_usage_request_hash_check') THEN
        ALTER TABLE provider_usage_events ADD CONSTRAINT provider_usage_request_hash_check
            CHECK(provider_request_id_hash IS NULL OR provider_request_id_hash ~ '^[0-9a-f]{64}$');
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_provider_usage_tenant_time
    ON provider_usage_events(tenant_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_provider_usage_request ON provider_usage_events(request_id);
CREATE INDEX IF NOT EXISTS idx_provider_usage_pending ON provider_usage_events(started_at)
    WHERE status='pending';

COMMIT;
