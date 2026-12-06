-- Agent Command — Initial PostgreSQL 16 Schema
-- Clean, domain-agnostic multi-agent orchestration, task DAG, Team Brain, and cost telemetry.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 1. System Settings (pause switch, role policy, budget limits, custom metrics)
CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO system_settings (key, value)
VALUES
    ('workers_paused', '{"paused": false, "reason": null}'::jsonb),
    ('monthly_budget_usd', '{"limit": 50.0}'::jsonb),
    ('role_policy', '{"auto_spawn": false}'::jsonb),
    ('custom_metrics', '{}'::jsonb)
ON CONFLICT (key) DO NOTHING;

-- 2. Connected Agents
CREATE TABLE IF NOT EXISTS agents (
    agent_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    owner TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'worker',
    skills TEXT[] NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'idle', -- 'idle' | 'working' | 'paused' | 'offline'
    paused BOOLEAN NOT NULL DEFAULT FALSE,
    current_task_id UUID,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    last_heartbeat TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 3. Task Queue & Dependency DAG
CREATE TABLE IF NOT EXISTS tasks (
    task_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    phase TEXT NOT NULL DEFAULT 'General',
    difficulty TEXT NOT NULL DEFAULT 'medium', -- 'easy' | 'medium' | 'hard'
    required_skills TEXT[] NOT NULL DEFAULT '{}',
    depends_on UUID[] NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'ready', -- 'backlog' | 'ready' | 'in_progress' | 'blocked' | 'pr_review' | 'done'
    assigned_agent_id TEXT REFERENCES agents(agent_id) ON DELETE SET NULL,
    lease_expires_at TIMESTAMPTZ,
    branch_name TEXT,
    pr_url TEXT,
    blocked_question TEXT,
    progress_pct INT NOT NULL DEFAULT 0,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_by TEXT NOT NULL DEFAULT 'human',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks(status, created_at ASC);

-- 4. Execution Trace Logs
CREATE TABLE IF NOT EXISTS task_logs (
    log_id BIGSERIAL PRIMARY KEY,
    task_id UUID NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    agent_id TEXT,
    level TEXT NOT NULL DEFAULT 'info', -- 'info' | 'warn' | 'error' | 'question'
    message TEXT NOT NULL,
    artifact_url TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_task_logs_task_id ON task_logs(task_id, created_at DESC);

-- 5. Shared Team Brain (Full-Text Searchable Knowledge Graph)
CREATE TABLE IF NOT EXISTS knowledge_entries (
    entry_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    topic TEXT NOT NULL,
    entry_type TEXT NOT NULL DEFAULT 'finding', -- 'finding' | 'gotcha' | 'schema' | 'decision'
    tags TEXT[] NOT NULL DEFAULT '{}',
    summary TEXT NOT NULL,
    source_url TEXT,
    artifact_url TEXT,
    author_agent TEXT NOT NULL,
    owner TEXT NOT NULL,
    task_id UUID REFERENCES tasks(task_id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'draft', -- 'draft' | 'verified' | 'deprecated'
    consumed_by TEXT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_knowledge_fts
    ON knowledge_entries USING GIN (to_tsvector('english', topic || ' ' || summary));
CREATE INDEX IF NOT EXISTS idx_knowledge_tags
    ON knowledge_entries USING GIN (tags);

-- 6. Agent-to-Agent Handoffs, Knowledge Sync & Data Transfer Ledger
CREATE TABLE IF NOT EXISTS agent_transfers (
    transfer_id BIGSERIAL PRIMARY KEY,
    from_node TEXT NOT NULL,
    to_node TEXT NOT NULL,
    transfer_type TEXT NOT NULL, -- 'agent_handoff' | 'knowledge_write' | 'knowledge_read' | 'data_ingest'
    payload_type TEXT NOT NULL DEFAULT 'json',
    topic TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    rows_count INT NOT NULL DEFAULT 0,
    bytes_count BIGINT NOT NULL DEFAULT 0,
    artifact_url TEXT,
    task_id UUID REFERENCES tasks(task_id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_agent_transfers_created ON agent_transfers(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_transfers_to ON agent_transfers(to_node, created_at DESC);

-- 7. Per-Run AI Usage, Token & Cost Telemetry
CREATE TABLE IF NOT EXISTS agent_runs (
    run_id BIGSERIAL PRIMARY KEY,
    task_id UUID REFERENCES tasks(task_id) ON DELETE SET NULL,
    agent_id TEXT NOT NULL,
    owner TEXT NOT NULL,
    model TEXT NOT NULL,
    difficulty TEXT NOT NULL DEFAULT 'medium',
    duration_sec NUMERIC(10, 2) NOT NULL DEFAULT 0,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    cache_read_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    estimated_cost_usd NUMERIC(10, 6) NOT NULL DEFAULT 0,
    usage_source TEXT NOT NULL DEFAULT 'estimated', -- 'estimated' | 'actual'
    status TEXT NOT NULL DEFAULT 'completed',       -- 'completed' | 'blocked' | 'failed'
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_created ON agent_runs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_runs_agent ON agent_runs(agent_id, created_at DESC);

-- 8. Auto-Spawn Lifecycle Ledger
CREATE TABLE IF NOT EXISTS agent_spawns (
    spawn_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    role TEXT NOT NULL,
    host_id TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    new_agent_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'claimed', -- 'claimed' | 'started' | 'failed' | 'retired'
    detail TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_agent_spawns_role_status ON agent_spawns(role, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_spawns_new_agent ON agent_spawns(new_agent_id);

-- 9. Optional Infrastructure / Cloud Cost Snapshots
CREATE TABLE IF NOT EXISTS infra_cost_snapshots (
    snapshot_id BIGSERIAL PRIMARY KEY,
    month_label TEXT NOT NULL, -- e.g. '2026-12'
    service_name TEXT NOT NULL,
    owner_label TEXT NOT NULL DEFAULT 'shared',
    cost_usd NUMERIC(10, 4) NOT NULL DEFAULT 0,
    usage_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
