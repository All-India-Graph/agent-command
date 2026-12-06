"""Agent Command Hub — Multi-Agent Mission Control & MCP Bridge API."""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from uuid import UUID

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

try:
    from .config import (
        APP_NAME,
        APP_SUBTITLE,
        DATABASE_URL,
        MONTHLY_BUDGET_USD,
        NOTIFY_WEBHOOK_URL,
        build_default_role_policy,
        parse_agent_keys,
        parse_allowed_roles,
    )
    from .pricing import estimate_run_cost_usd
except ImportError:  # pragma: no cover - direct `uvicorn main:app` inside hub/
    from config import (  # type: ignore
        APP_NAME,
        APP_SUBTITLE,
        DATABASE_URL,
        MONTHLY_BUDGET_USD,
        NOTIFY_WEBHOOK_URL,
        build_default_role_policy,
        parse_agent_keys,
        parse_allowed_roles,
    )
    from pricing import estimate_run_cost_usd  # type: ignore


AGENT_KEYS = parse_agent_keys()
AGENT_ROLES = parse_allowed_roles()
DEFAULT_ROLE_POLICY = build_default_role_policy(AGENT_ROLES)
SPAWN_ORDER = tuple(
    r for r in ("scrum", "worker", "unblocker", "researcher", "scout") if r in AGENT_ROLES
) + tuple(r for r in AGENT_ROLES if r not in ("scrum", "worker", "unblocker", "researcher", "scout"))

STATIC_DIR = Path(__file__).resolve().parent / "static"

_pool: Optional[ConnectionPool] = None


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(conninfo=DATABASE_URL, min_size=1, max_size=10, open=True)
    return _pool


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


app = FastAPI(title=f"{APP_NAME} — Mission Control", lifespan=lifespan)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def verify_agent_key(x_api_key: Optional[str] = Header(default=None)) -> str:
    if not x_api_key or x_api_key not in AGENT_KEYS:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")
    return AGENT_KEYS[x_api_key]


def infer_role(agent_id: str) -> str:
    aid = agent_id.lower()
    for needle, role in (
        ("scrum", "scrum"),
        ("reviewer", "pr-reviewer"),
        ("researcher", "researcher"),
        ("scout", "scout"),
        ("unblocker", "unblocker"),
        ("optimizer", "optimizer"),
    ):
        if needle in aid and role in AGENT_ROLES:
            return role
    return "worker" if "worker" in AGENT_ROLES else AGENT_ROLES[0]


def _spawn_agent_name(cur: Any, role: str, source: str, live_window_sec: int) -> str:
    src = re.sub(r"[^a-z0-9]+", "-", (source or "agent").lower()).strip("-")[:16] or "agent"
    role_slug = re.sub(r"[^a-z0-9]+", "-", role.lower()).strip("-")[:16] or "worker"
    base = f"{src}-{role_slug}"
    for n in range(1, 50):
        name = base if n == 1 else f"{base}-{n}"
        cur.execute(
            """
            SELECT 1 WHERE EXISTS (
                SELECT 1 FROM agents WHERE agent_id = %s
                  AND last_heartbeat > NOW() - make_interval(secs => %s)
            ) OR EXISTS (
                SELECT 1 FROM agent_spawns
                WHERE new_agent_id = %s AND status IN ('claimed', 'started')
            )
            """,
            (name, live_window_sec, name),
        )
        if not cur.fetchone():
            return name
    return f"{base}-{datetime.now(timezone.utc).strftime('%H%M%S')}"


def _load_role_policy(cur: Any) -> dict[str, Any]:
    cur.execute("SELECT value FROM system_settings WHERE key = 'role_policy'")
    row = cur.fetchone()
    stored = (row["value"] if row else None) or {}
    policy = {**DEFAULT_ROLE_POLICY, **{k: v for k, v in stored.items() if k != "roles"}}
    roles = {r: dict(v) for r, v in DEFAULT_ROLE_POLICY["roles"].items()}
    for r, v in (stored.get("roles") or {}).items():
        if isinstance(v, dict):
            roles[r] = {**roles.get(r, {"min": 0, "spawnable": True}), **v}
    policy["roles"] = roles
    return policy


def _role_coverage(cur: Any, policy: dict[str, Any]) -> dict[str, dict[str, Any]]:
    cur.execute(
        """
        SELECT agent_id, role, paused,
               last_heartbeat > NOW() - make_interval(secs => %s) AS live
        FROM agents
        """,
        (policy["live_window_sec"],),
    )
    rows = cur.fetchall()
    all_roles = list(dict.fromkeys([*policy["roles"].keys(), *(r["role"] or "worker" for r in rows)]))
    out: dict[str, dict[str, Any]] = {}
    for role in all_roles:
        cfg = policy["roles"].get(role, {})
        mine = [r for r in rows if (r["role"] or "worker") == role]
        live = [r["agent_id"] for r in mine if r["live"] and not r["paused"]]
        paused = [r["agent_id"] for r in mine if r["paused"] and r["live"]]
        out[role] = {
            "live": live,
            "paused": paused,
            "min": int(cfg.get("min", 0)),
            "max": cfg.get("max"),
            "spawnable": bool(cfg.get("spawnable", False)),
            "missing": len(live) < int(cfg.get("min", 0)),
        }
    return out


async def notify_webhook(content: str) -> None:
    if not NOTIFY_WEBHOOK_URL:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            # Compatible with Discord (`content`) and Slack (`text`) webhooks
            await client.post(NOTIFY_WEBHOOK_URL, json={"content": content, "text": content})
    except Exception:
        pass


# --- Pydantic Models ---
class RegisterAgentReq(BaseModel):
    agent_id: str
    display_name: str
    skills: list[str] = Field(default_factory=list)
    role: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SpawnClaimReq(BaseModel):
    agent_id: str
    host_id: str
    roles: list[str] = Field(default_factory=list)
    sources: dict[str, str] = Field(default_factory=dict)
    free_slots: int = 1


class SpawnReportReq(BaseModel):
    status: str  # started | failed | retired
    detail: Optional[str] = None


class RolePolicyUpdateReq(BaseModel):
    auto_spawn: Optional[bool] = None
    roles: Optional[dict[str, dict[str, Any]]] = None


class CreateTaskReq(BaseModel):
    title: str
    description: str = ""
    phase: str = "General"
    difficulty: str = "medium"  # easy | medium | hard
    required_skills: list[str] = Field(default_factory=list)
    depends_on: list[UUID] = Field(default_factory=list)
    status: str = "ready"
    metadata: dict[str, Any] = Field(default_factory=dict)


class ClaimTaskReq(BaseModel):
    agent_id: str
    lease_minutes: int = 30


class PromoteTaskReq(BaseModel):
    agent_id: str = "scrum-master"
    target_agent_id: Optional[str] = None
    reason: str = ""


class ReleaseTaskReq(BaseModel):
    agent_id: str
    reason: str = "Worker restarted cleanly"


class NextTaskReq(BaseModel):
    agent_id: str
    lease_minutes: int = 30


class TaskLogReq(BaseModel):
    agent_id: str
    level: str = "info"
    message: str
    progress_pct: Optional[int] = None
    artifact_url: Optional[str] = None


class BlockTaskReq(BaseModel):
    agent_id: str
    question: str


class UnblockTaskReq(BaseModel):
    agent_id: str = "human"
    next_status: str = "ready"  # ready | done
    note: Optional[str] = None


class CompleteTaskReq(BaseModel):
    agent_id: str
    branch_name: Optional[str] = None
    pr_url: Optional[str] = None
    summary: str = ""


class RecordAgentRunReq(BaseModel):
    agent_id: str
    task_id: Optional[UUID] = None
    model: str = "claude-sonnet-4"
    difficulty: str = "medium"
    duration_sec: float = 0.0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: Optional[float] = None
    usage_source: str = "estimated"
    status: str = "completed"


class BackfillUsageItem(BaseModel):
    task_id: UUID
    agent_id: Optional[str] = None
    model: Optional[str] = None
    input_tokens: int
    cache_read_tokens: int = 0
    output_tokens: int


class BackfillUsageReq(BaseModel):
    items: list[BackfillUsageItem]


class SaveKnowledgeReq(BaseModel):
    topic: str
    entry_type: str = "finding"  # finding | gotcha | schema | decision
    tags: list[str] = Field(default_factory=list)
    summary: str
    source_url: Optional[str] = None
    artifact_url: Optional[str] = None
    author_agent: str
    task_id: Optional[UUID] = None


class SendTransferReq(BaseModel):
    from_node: str
    to_node: str
    transfer_type: str = "agent_handoff"  # agent_handoff | data_ingest | knowledge_write | knowledge_read
    payload_type: str = "json"
    topic: str
    summary: str = ""
    rows_count: int = 0
    bytes_count: int = 0
    artifact_url: Optional[str] = None
    task_id: Optional[UUID] = None


class PauseToggleReq(BaseModel):
    paused: bool
    reason: Optional[str] = None


class ReportMetricsReq(BaseModel):
    metrics: dict[str, int | float]


# --- UI & Health ---
@app.get("/")
def serve_ui() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/health")
def health() -> dict[str, str]:
    with get_pool().connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok", "app": APP_NAME}


# --- Mission Control Dashboard API ---
@app.get("/api/state")
def get_state() -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT 500")
        tasks = cur.fetchall()

        cur.execute(
            """
            SELECT agent_id, display_name, owner, skills, paused, role, metadata,
                   CASE
                     WHEN paused THEN 'paused'
                     WHEN last_heartbeat < NOW() - INTERVAL '2 minutes' THEN 'offline'
                     ELSE status
                   END AS status,
                   current_task_id, last_heartbeat, created_at
            FROM agents
            ORDER BY last_heartbeat DESC
            """
        )
        agents = cur.fetchall()

        cur.execute("SELECT * FROM task_logs ORDER BY created_at DESC LIMIT 100")
        logs = cur.fetchall()

        cur.execute(
            """
            SELECT entry_id, topic, entry_type, tags, summary, source_url,
                   artifact_url, author_agent, owner, status, consumed_by, created_at
            FROM knowledge_entries
            ORDER BY created_at DESC
            LIMIT 100
            """
        )
        knowledge = cur.fetchall()

        cur.execute("SELECT * FROM agent_transfers ORDER BY created_at DESC LIMIT 80")
        transfers = cur.fetchall()

        cur.execute("SELECT key, value FROM system_settings")
        settings = {row["key"]: row["value"] for row in cur.fetchall()}

        cur.execute(
            """
            SELECT service_name, owner_label, SUM(cost_usd)::float AS total_usd
            FROM infra_cost_snapshots
            WHERE month_label = to_char(NOW(), 'YYYY-MM')
            GROUP BY service_name, owner_label
            ORDER BY total_usd DESC
            """
        )
        infra_costs = cur.fetchall()

        ai_summary: dict[str, Any] = {
            "total_runs": 0,
            "distinct_tasks": 0,
            "total_cost_usd": 0.0,
            "avg_cost_per_task_usd": 0.0,
            "avg_cost_per_run_usd": 0.0,
            "total_input_tokens": 0,
            "total_cache_read_tokens": 0,
            "total_output_tokens": 0,
            "avg_duration_sec": 0.0,
            "actual_runs": 0,
            "by_agent": [],
            "by_model": [],
            "recent_runs": [],
        }
        cur.execute(
            """
            SELECT
                COUNT(*)::int AS total_runs,
                COUNT(DISTINCT task_id) FILTER (WHERE task_id IS NOT NULL)::int AS distinct_tasks,
                COALESCE(SUM(estimated_cost_usd), 0)::float AS total_cost_usd,
                COALESCE(
                    SUM(estimated_cost_usd) / NULLIF(COUNT(DISTINCT task_id) FILTER (WHERE task_id IS NOT NULL), 0),
                    AVG(estimated_cost_usd),
                    0
                )::float AS avg_cost_per_task_usd,
                COALESCE(AVG(estimated_cost_usd), 0)::float AS avg_cost_per_run_usd,
                COALESCE(SUM(input_tokens), 0)::bigint AS total_input_tokens,
                COALESCE(SUM(cache_read_tokens), 0)::bigint AS total_cache_read_tokens,
                COALESCE(SUM(output_tokens), 0)::bigint AS total_output_tokens,
                COALESCE(AVG(duration_sec) FILTER (WHERE task_id IS NOT NULL), AVG(duration_sec), 0)::float AS avg_duration_sec,
                COUNT(*) FILTER (WHERE usage_source = 'actual')::int AS actual_runs
            FROM agent_runs
            """
        )
        agg = cur.fetchone()
        if agg:
            ai_summary.update(agg)

        cur.execute(
            """
            SELECT agent_id, owner,
                   COUNT(*)::int AS runs,
                   COUNT(*) FILTER (WHERE usage_source = 'actual')::int AS actual_runs,
                   COALESCE(SUM(estimated_cost_usd), 0)::float AS total_cost_usd,
                   COALESCE(AVG(estimated_cost_usd), 0)::float AS avg_cost_usd,
                   COALESCE(SUM(input_tokens), 0)::bigint AS input_tokens,
                   COALESCE(SUM(cache_read_tokens), 0)::bigint AS cache_read_tokens,
                   COALESCE(SUM(output_tokens), 0)::bigint AS output_tokens,
                   COALESCE(AVG(duration_sec), 0)::float AS avg_duration_sec
            FROM agent_runs
            GROUP BY agent_id, owner
            ORDER BY total_cost_usd DESC
            """
        )
        ai_summary["by_agent"] = cur.fetchall()

        cur.execute(
            """
            SELECT model,
                   COUNT(*)::int AS runs,
                   COALESCE(SUM(estimated_cost_usd), 0)::float AS total_cost_usd,
                   COALESCE(AVG(estimated_cost_usd), 0)::float AS avg_cost_usd,
                   COALESCE(SUM(input_tokens), 0)::bigint AS input_tokens,
                   COALESCE(SUM(cache_read_tokens), 0)::bigint AS cache_read_tokens,
                   COALESCE(SUM(output_tokens), 0)::bigint AS output_tokens
            FROM agent_runs
            GROUP BY model
            ORDER BY total_cost_usd DESC
            """
        )
        ai_summary["by_model"] = cur.fetchall()

        cur.execute(
            """
            SELECT r.run_id, r.task_id, t.title AS task_title, r.agent_id, r.owner,
                   r.model, r.difficulty, r.duration_sec::float AS duration_sec,
                   r.input_tokens, r.cache_read_tokens, r.output_tokens,
                   r.estimated_cost_usd::float AS estimated_cost_usd,
                   r.usage_source, r.status, r.created_at
            FROM agent_runs r
            LEFT JOIN tasks t ON t.task_id = r.task_id
            ORDER BY r.created_at DESC
            LIMIT 20
            """
        )
        ai_summary["recent_runs"] = cur.fetchall()

        policy = _load_role_policy(cur)
        role_state = {
            "auto_spawn": bool(policy.get("auto_spawn")),
            "coverage": _role_coverage(cur, policy),
        }

    mtd_usd = sum(float(c["total_usd"]) for c in infra_costs)
    budget_limit = float((settings.get("monthly_budget_usd") or {}).get("limit", MONTHLY_BUDGET_USD))
    return {
        "branding": {"name": APP_NAME, "subtitle": APP_SUBTITLE},
        "roles": role_state,
        "tasks": tasks,
        "agents": agents,
        "logs": logs,
        "knowledge": knowledge,
        "transfers": transfers,
        "metrics": settings.get("custom_metrics") or {},
        "paused": settings.get("workers_paused", {"paused": False, "reason": None}),
        "ai_cost": ai_summary,
        "infra_cost": {
            "month": datetime.now(timezone.utc).strftime("%Y-%m"),
            "budget_usd": budget_limit,
            "mtd_usd": round(mtd_usd, 4),
            "breakdown": infra_costs,
        },
    }


@app.post("/api/tasks")
def create_task(req: CreateTaskReq) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO tasks (title, description, phase, difficulty, required_skills, depends_on, status, metadata)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            RETURNING *
            """,
            (
                req.title,
                req.description,
                req.phase,
                req.difficulty,
                req.required_skills,
                req.depends_on,
                req.status,
                json.dumps(req.metadata),
            ),
        )
        row = cur.fetchone()
        conn.commit()
    return {"task": row}


@app.post("/api/tasks/{task_id}/unblock")
def ui_unblock_task(task_id: UUID, req: UnblockTaskReq) -> dict[str, Any]:
    return _unblock_task_impl(task_id, req)


@app.post("/api/agents/{agent_id}/pause")
def toggle_agent_pause(agent_id: str, req: PauseToggleReq) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            UPDATE agents
            SET paused = %s,
                status = CASE WHEN %s THEN 'paused' ELSE 'idle' END
            WHERE agent_id = %s
            RETURNING agent_id, display_name, paused, status
            """,
            (req.paused, req.paused, agent_id),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Agent not found")
        conn.commit()
    return {"agent": row}


@app.post("/api/system/pause")
async def toggle_pause(req: PauseToggleReq) -> dict[str, Any]:
    payload = {"paused": req.paused, "reason": req.reason}
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO system_settings (key, value, updated_at)
            VALUES ('workers_paused', %s::jsonb, NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """,
            (json.dumps(payload),),
        )
        conn.commit()
    if req.paused:
        await notify_webhook(
            f"🛑 **{APP_NAME} PAUSED** all agent task claims. Reason: {req.reason or 'Manual toggle'}"
        )
    return payload


@app.post("/api/webhooks/budget")
async def budget_webhook(payload: dict[str, Any]) -> dict[str, str]:
    cost_amount = float(payload.get("costAmount", 0))
    budget_amount = float(payload.get("budgetAmount", MONTHLY_BUDGET_USD or 1))
    pct = (cost_amount / budget_amount) * 100 if budget_amount else 0
    if pct >= 100:
        await toggle_pause(
            PauseToggleReq(paused=True, reason=f"Budget reached {pct:.1f}% (${cost_amount:.2f})")
        )
        return {"action": "paused"}
    if pct >= 80:
        await notify_webhook(
            f"⚠️ **{APP_NAME} Budget Alert:** {pct:.1f}% used (${cost_amount:.2f} / ${budget_amount:.2f})"
        )
    return {"action": "notified"}


@app.get("/api/roles/policy")
def get_role_policy() -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        policy = _load_role_policy(cur)
        coverage = _role_coverage(cur, policy)
        cur.execute("SELECT * FROM agent_spawns ORDER BY created_at DESC LIMIT 20")
        return {"policy": policy, "coverage": coverage, "recent_spawns": cur.fetchall()}


@app.post("/api/roles/policy")
def update_role_policy(req: RolePolicyUpdateReq) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT value FROM system_settings WHERE key = 'role_policy'")
        row = cur.fetchone()
        stored = dict((row["value"] if row else None) or {})
        if req.auto_spawn is not None:
            stored["auto_spawn"] = req.auto_spawn
        if req.roles:
            roles = dict(stored.get("roles") or {})
            for r, v in req.roles.items():
                roles[r] = {**roles.get(r, {}), **v}
            stored["roles"] = roles
        cur.execute(
            """
            INSERT INTO system_settings (key, value, updated_at)
            VALUES ('role_policy', %s::jsonb, NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """,
            (json.dumps(stored),),
        )
        conn.commit()
        return {"policy": _load_role_policy(cur)}


# --- Internal Helpers ---
def _unblock_ready_dependents(cur: Any) -> int:
    """Promote backlog tasks to 'ready' once all task IDs in depends_on are done/pr_review."""
    cur.execute(
        """
        UPDATE tasks t
        SET status = 'ready', updated_at = NOW()
        WHERE t.status = 'backlog'
          AND array_length(t.depends_on, 1) > 0
          AND NOT EXISTS (
              SELECT 1 FROM unnest(t.depends_on) dep_id
              JOIN tasks d ON d.task_id = dep_id
              WHERE d.status NOT IN ('done', 'pr_review')
          )
        """
    )
    return cur.rowcount


def _unblock_task_impl(task_id: UUID, req: UnblockTaskReq) -> dict[str, Any]:
    target_status = req.next_status if req.next_status in ("ready", "done") else "ready"
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            UPDATE tasks
            SET status = %s,
                assigned_agent_id = CASE WHEN %s = 'ready' THEN NULL ELSE assigned_agent_id END,
                lease_expires_at = NULL,
                blocked_question = NULL,
                progress_pct = CASE WHEN %s = 'done' THEN 100 ELSE progress_pct END,
                updated_at = NOW()
            WHERE task_id = %s
              AND status = 'blocked'
            RETURNING *
            """,
            (target_status, target_status, target_status, task_id),
        )
        task = cur.fetchone()
        if not task:
            conn.rollback()
            raise HTTPException(status_code=404, detail="Blocked task not found")
        cur.execute(
            "INSERT INTO task_logs (task_id, agent_id, level, message) VALUES (%s, %s, 'info', %s)",
            (task_id, req.agent_id, req.note or f"Unblocked -> {target_status} by {req.agent_id}"),
        )
        unblocked = _unblock_ready_dependents(cur) if target_status == "done" else 0
        conn.commit()
    return {"status": target_status, "task": task, "unblocked_tasks": unblocked}


# --- MCP / Universal Agent Bridge Endpoints ---
@app.post("/mcp/register_agent")
def mcp_register_agent(req: RegisterAgentReq, owner: str = Depends(verify_agent_key)) -> dict[str, Any]:
    role = req.role.strip().lower() if req.role else None
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        if role is None:
            cur.execute(
                """
                SELECT role FROM agent_spawns
                WHERE new_agent_id = %s AND status IN ('claimed', 'started')
                ORDER BY created_at DESC LIMIT 1
                """,
                (req.agent_id,),
            )
            spawned = cur.fetchone()
            role = spawned["role"] if spawned else None
        cur.execute(
            """
            INSERT INTO agents (agent_id, display_name, owner, skills, status, last_heartbeat, role, metadata)
            VALUES (%s, %s, %s, %s, 'idle', NOW(), %s, %s::jsonb)
            ON CONFLICT (agent_id) DO UPDATE
            SET display_name = EXCLUDED.display_name,
                owner = EXCLUDED.owner,
                skills = EXCLUDED.skills,
                last_heartbeat = NOW(),
                role = COALESCE(%s, agents.role),
                metadata = agents.metadata || EXCLUDED.metadata
            RETURNING *
            """,
            (
                req.agent_id,
                req.display_name,
                owner,
                req.skills,
                role or infer_role(req.agent_id),
                json.dumps(req.metadata),
                role,
            ),
        )
        agent = cur.fetchone()
        conn.commit()
    return {"agent": agent}


@app.get("/mcp/roles")
def mcp_roles(_: str = Depends(verify_agent_key)) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        policy = _load_role_policy(cur)
        return {"policy": policy, "coverage": _role_coverage(cur, policy)}


@app.post("/mcp/spawn/claim")
def mcp_spawn_claim(req: SpawnClaimReq, _: str = Depends(verify_agent_key)) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        policy = _load_role_policy(cur)
        if not policy.get("auto_spawn"):
            return {"spawn": None, "reason": "auto_spawn disabled"}
        cur.execute("SELECT value FROM system_settings WHERE key = 'workers_paused'")
        row = cur.fetchone()
        if row and row["value"].get("paused"):
            return {"spawn": None, "reason": "system paused"}
        if req.free_slots <= 0:
            return {"spawn": None, "reason": "host has no free slots"}

        cur.execute("SELECT pg_advisory_xact_lock(hashtext('agent-command-spawn'))")
        coverage = _role_coverage(cur, policy)
        host = re.sub(r"[^a-z0-9-]+", "-", req.host_id.lower()).strip("-")[:40] or "host"
        candidate_roles = list(dict.fromkeys([*SPAWN_ORDER, *req.roles]))
        for role in candidate_roles:
            cov = coverage.get(role) or {}
            if role not in req.roles or not cov.get("spawnable") or not cov.get("missing"):
                continue
            cur.execute(
                """
                SELECT 1 FROM agent_spawns
                WHERE role = %s AND status <> 'retired'
                  AND created_at > NOW() - make_interval(secs => %s)
                LIMIT 1
                """,
                (role, policy["spawn_cooldown_sec"]),
            )
            if cur.fetchone():
                continue
            new_agent_id = _spawn_agent_name(cur, role, req.sources.get(role, ""), policy["live_window_sec"])
            cur.execute(
                """
                INSERT INTO agent_spawns (role, host_id, requested_by, new_agent_id)
                VALUES (%s, %s, %s, %s)
                RETURNING *
                """,
                (role, host, req.agent_id, new_agent_id),
            )
            spawn = cur.fetchone()
            conn.commit()
            return {"spawn": spawn}
        conn.commit()
    return {"spawn": None, "reason": "all roles covered"}


@app.post("/mcp/spawn/{spawn_id}/report")
def mcp_spawn_report(spawn_id: UUID, req: SpawnReportReq, _: str = Depends(verify_agent_key)) -> dict[str, Any]:
    if req.status not in ("started", "failed", "retired"):
        raise HTTPException(status_code=400, detail="status must be started | failed | retired")
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "UPDATE agent_spawns SET status = %s, detail = %s, updated_at = NOW() WHERE spawn_id = %s RETURNING *",
            (req.status, (req.detail or "")[:2000], spawn_id),
        )
        row = cur.fetchone()
        conn.commit()
    if not row:
        raise HTTPException(status_code=404, detail="Unknown spawn_id")
    return {"spawn": row}


@app.get("/mcp/agents/{agent_id}/should_retire")
def mcp_should_retire(agent_id: str, _: str = Depends(verify_agent_key)) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        policy = _load_role_policy(cur)
        cur.execute(
            """
            SELECT * FROM agent_spawns
            WHERE new_agent_id = %s AND status IN ('claimed', 'started')
            ORDER BY created_at DESC LIMIT 1
            """,
            (agent_id,),
        )
        spawn = cur.fetchone()
        if not spawn:
            return {"retire": False, "reason": "not an active auto-spawned agent"}
        cur.execute("SELECT role, status, created_at FROM agents WHERE agent_id = %s", (agent_id,))
        me = cur.fetchone()
        if not me:
            return {"retire": False, "reason": "not registered yet"}
        role = me["role"] or spawn["role"]
        cur.execute(
            """
            SELECT a.agent_id, a.created_at,
                   EXISTS (
                       SELECT 1 FROM agent_spawns s
                       WHERE s.new_agent_id = a.agent_id AND s.status IN ('claimed', 'started')
                   ) AS spawned
            FROM agents a
            WHERE a.role = %s AND a.agent_id <> %s AND NOT a.paused
              AND a.last_heartbeat > NOW() - make_interval(secs => %s)
            """,
            (role, agent_id, policy["live_window_sec"]),
        )
        others = cur.fetchall()
        retire, reason = False, "only live agent of its role"
        if others:
            singleton = (policy["roles"].get(role) or {}).get("max") == 1
            if singleton:
                if any(not o["spawned"] for o in others):
                    retire, reason = True, "a regular agent of this role is back"
                elif any(o["created_at"] < me["created_at"] for o in others):
                    retire, reason = True, "an older auto-spawned agent holds this role"
                else:
                    reason = "oldest auto-spawned agent of singleton role"
            elif me["status"] != "working":
                cur.execute(
                    """
                    SELECT GREATEST(
                        COALESCE((SELECT MAX(created_at) FROM task_logs WHERE agent_id = %s), %s),
                        %s
                    ) AS last_active
                    """,
                    (agent_id, spawn["created_at"], spawn["created_at"]),
                )
                last_active = cur.fetchone()["last_active"]
                idle = (datetime.now(timezone.utc) - last_active).total_seconds()
                if idle >= policy["idle_retire_sec"]:
                    retire, reason = True, f"idle {int(idle)}s and other {role} agents are live"
                else:
                    reason = f"idle {int(idle)}s < {policy['idle_retire_sec']}s"
            else:
                reason = "working"
        if retire:
            cur.execute(
                "UPDATE agent_spawns SET status = 'retired', detail = %s, updated_at = NOW() WHERE spawn_id = %s",
                (reason, spawn["spawn_id"]),
            )
            conn.commit()
        return {"retire": retire, "reason": reason, "role": role}


@app.get("/mcp/tasks/ready")
def mcp_list_ready_tasks(
    skill: Optional[str] = Query(default=None),
    _: str = Depends(verify_agent_key),
) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        if skill:
            cur.execute(
                """
                SELECT * FROM tasks
                WHERE status = 'ready'
                  AND (%s = ANY(required_skills) OR array_length(required_skills, 1) IS NULL)
                ORDER BY created_at ASC
                """,
                (skill,),
            )
        else:
            cur.execute("SELECT * FROM tasks WHERE status = 'ready' ORDER BY created_at ASC")
        return {"tasks": cur.fetchall()}


@app.post("/mcp/tasks/next")
def mcp_next_task(req: NextTaskReq, _: str = Depends(verify_agent_key)) -> dict[str, Any]:
    """Pull-based dispatcher: unblocks DAG dependents, matches agent skills, claims atomically."""
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT value FROM system_settings WHERE key = 'workers_paused'")
        row = cur.fetchone()
        if row and row["value"].get("paused"):
            raise HTTPException(status_code=423, detail="System is currently PAUSED by admin or budget guard")

        _unblock_ready_dependents(cur)

        cur.execute("SELECT skills, paused FROM agents WHERE agent_id = %s", (req.agent_id,))
        agent_row = cur.fetchone()
        if agent_row and agent_row.get("paused"):
            raise HTTPException(status_code=423, detail=f"Agent {req.agent_id} is PAUSED via Mission Control UI")
        agent_skills = agent_row["skills"] if agent_row else []

        lease_until = datetime.now(timezone.utc) + timedelta(minutes=req.lease_minutes)
        cur.execute(
            """
            WITH candidate AS (
                SELECT task_id
                FROM tasks
                WHERE (
                    status = 'ready'
                    OR (status = 'in_progress' AND lease_expires_at < NOW())
                )
                  AND (
                    array_length(required_skills, 1) IS NULL
                    OR required_skills && %s::text[]
                  )
                ORDER BY
                    (CASE WHEN required_skills && %s::text[] THEN 0 ELSE 1 END),
                    created_at ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE tasks t
            SET status = 'in_progress',
                assigned_agent_id = %s,
                lease_expires_at = %s,
                updated_at = NOW()
            FROM candidate c
            WHERE t.task_id = c.task_id
            RETURNING t.*
            """,
            (agent_skills, agent_skills, req.agent_id, lease_until),
        )
        task = cur.fetchone()
        if not task:
            cur.execute(
                "UPDATE agents SET status = 'idle', current_task_id = NULL, last_heartbeat = NOW() WHERE agent_id = %s",
                (req.agent_id,),
            )
            conn.commit()
            return {"task": None, "message": "No ready tasks right now; agent marked idle."}

        cur.execute(
            "UPDATE agents SET status = 'working', current_task_id = %s, last_heartbeat = NOW() WHERE agent_id = %s",
            (task["task_id"], req.agent_id),
        )
        cur.execute(
            "INSERT INTO task_logs (task_id, agent_id, level, message) VALUES (%s, %s, 'info', 'Auto-dispatched via /mcp/tasks/next')",
            (task["task_id"], req.agent_id),
        )
        conn.commit()
    return {"task": task}


@app.post("/mcp/tasks/{task_id}/claim")
def mcp_claim_task(
    task_id: UUID,
    req: ClaimTaskReq,
    _: str = Depends(verify_agent_key),
) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT value FROM system_settings WHERE key = 'workers_paused'")
        row = cur.fetchone()
        if row and row["value"].get("paused"):
            raise HTTPException(status_code=423, detail="System is currently PAUSED by admin or budget guard")

        lease_until = datetime.now(timezone.utc) + timedelta(minutes=req.lease_minutes)
        cur.execute(
            """
            UPDATE tasks
            SET status = 'in_progress',
                assigned_agent_id = %s,
                lease_expires_at = %s,
                updated_at = NOW()
            WHERE task_id = %s AND (status = 'ready' OR (status = 'in_progress' AND lease_expires_at < NOW()))
            RETURNING *
            """,
            (req.agent_id, lease_until, task_id),
        )
        task = cur.fetchone()
        if not task:
            raise HTTPException(status_code=409, detail="Task already claimed or not ready")

        cur.execute(
            "UPDATE agents SET status = 'working', current_task_id = %s, last_heartbeat = NOW() WHERE agent_id = %s",
            (task_id, req.agent_id),
        )
        cur.execute(
            "INSERT INTO task_logs (task_id, agent_id, level, message) VALUES (%s, %s, 'info', 'Claimed task')",
            (task_id, req.agent_id),
        )
        conn.commit()
    return {"task": task}


@app.post("/mcp/tasks/{task_id}/promote")
def mcp_promote_task(
    task_id: UUID,
    req: PromoteTaskReq,
    _: str = Depends(verify_agent_key),
) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT value FROM system_settings WHERE key = 'workers_paused'")
        row = cur.fetchone()
        if row and row["value"].get("paused"):
            raise HTTPException(status_code=423, detail="System is currently PAUSED by admin or budget guard")

        cur.execute(
            """
            UPDATE tasks t
            SET status = 'ready', updated_at = NOW()
            WHERE t.task_id = %s
              AND t.status = 'backlog'
              AND NOT EXISTS (
                  SELECT 1 FROM unnest(t.depends_on) dep_id
                  JOIN tasks d ON d.task_id = dep_id
                  WHERE d.status NOT IN ('done', 'pr_review')
              )
            RETURNING t.*
            """,
            (task_id,),
        )
        task = cur.fetchone()
        if not task:
            raise HTTPException(status_code=409, detail="Task is not in backlog or has unfinished dependencies")

        target_note = f" for {req.target_agent_id}" if req.target_agent_id else ""
        reason_note = f" ({req.reason})" if req.reason else ""
        cur.execute(
            "INSERT INTO task_logs (task_id, agent_id, level, message) VALUES (%s, %s, 'info', %s)",
            (task_id, req.agent_id, f"Promoted backlog -> ready by {req.agent_id}{target_note}{reason_note}"),
        )
        conn.commit()
    return {"task": task}


@app.post("/mcp/tasks/release_orphans")
def mcp_release_orphans(req: ReleaseTaskReq, _: str = Depends(verify_agent_key)) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            UPDATE tasks
            SET status = 'ready',
                assigned_agent_id = NULL,
                lease_expires_at = NULL,
                progress_pct = 0,
                updated_at = NOW()
            WHERE status = 'in_progress'
              AND assigned_agent_id = %s
            RETURNING task_id, title
            """,
            (req.agent_id,),
        )
        released = cur.fetchall()
        for t in released:
            cur.execute(
                "INSERT INTO task_logs (task_id, agent_id, level, message) VALUES (%s, %s, 'warn', %s)",
                (t["task_id"], req.agent_id, f"Released back to ready ({req.reason})"),
            )
        cur.execute(
            "UPDATE agents SET status = 'idle', current_task_id = NULL, last_heartbeat = NOW() WHERE agent_id = %s",
            (req.agent_id,),
        )
        conn.commit()
    return {"released": released, "count": len(released)}


@app.post("/mcp/tasks/{task_id}/release")
def mcp_release_task(
    task_id: UUID,
    req: ReleaseTaskReq,
    _: str = Depends(verify_agent_key),
) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            UPDATE tasks
            SET status = 'ready',
                assigned_agent_id = NULL,
                lease_expires_at = NULL,
                progress_pct = 0,
                updated_at = NOW()
            WHERE task_id = %s
              AND status = 'in_progress'
              AND assigned_agent_id = %s
            RETURNING task_id, title
            """,
            (task_id, req.agent_id),
        )
        task = cur.fetchone()
        if task:
            cur.execute(
                "INSERT INTO task_logs (task_id, agent_id, level, message) VALUES (%s, %s, 'warn', %s)",
                (task_id, req.agent_id, f"Released back to ready ({req.reason})"),
            )
        cur.execute(
            "UPDATE agents SET status = 'idle', current_task_id = NULL, last_heartbeat = NOW() WHERE agent_id = %s",
            (req.agent_id,),
        )
        conn.commit()
    return {"released": bool(task), "task": task}


@app.post("/mcp/tasks/{task_id}/log")
def mcp_log_task(task_id: UUID, req: TaskLogReq, _: str = Depends(verify_agent_key)) -> dict[str, str]:
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO task_logs (task_id, agent_id, level, message, artifact_url)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (task_id, req.agent_id, req.level, req.message, req.artifact_url),
        )
        if req.progress_pct is not None:
            conn.execute(
                "UPDATE tasks SET progress_pct = %s, updated_at = NOW() WHERE task_id = %s",
                (max(0, min(100, req.progress_pct)), task_id),
            )
        conn.execute("UPDATE agents SET last_heartbeat = NOW() WHERE agent_id = %s", (req.agent_id,))
        conn.commit()
    return {"status": "logged"}


@app.post("/mcp/tasks/{task_id}/block")
async def mcp_block_task(task_id: UUID, req: BlockTaskReq, _: str = Depends(verify_agent_key)) -> dict[str, str]:
    with get_pool().connection() as conn:
        conn.execute(
            "UPDATE tasks SET status = 'blocked', blocked_question = %s, updated_at = NOW() WHERE task_id = %s",
            (req.question, task_id),
        )
        conn.execute(
            "UPDATE agents SET status = 'idle', current_task_id = NULL, last_heartbeat = NOW() WHERE agent_id = %s",
            (req.agent_id,),
        )
        conn.execute(
            "INSERT INTO task_logs (task_id, agent_id, level, message) VALUES (%s, %s, 'question', %s)",
            (task_id, req.agent_id, req.question),
        )
        conn.commit()
    await notify_webhook(f"❓ **Agent `{req.agent_id}` needs human input** on task `{task_id}`:\n> {req.question}")
    return {"status": "blocked"}


@app.post("/mcp/tasks/{task_id}/unblock")
def mcp_unblock_task(
    task_id: UUID,
    req: UnblockTaskReq,
    _: str = Depends(verify_agent_key),
) -> dict[str, Any]:
    return _unblock_task_impl(task_id, req)


@app.post("/mcp/tasks/{task_id}/complete")
async def mcp_complete_task(
    task_id: UUID,
    req: CompleteTaskReq,
    _: str = Depends(verify_agent_key),
) -> dict[str, Any]:
    next_status = "pr_review" if req.pr_url else "done"
    with get_pool().connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE tasks
            SET status = %s, branch_name = %s, pr_url = %s, progress_pct = 100, updated_at = NOW()
            WHERE task_id = %s
            """,
            (next_status, req.branch_name, req.pr_url, task_id),
        )
        cur.execute(
            "UPDATE agents SET status = 'idle', current_task_id = NULL, last_heartbeat = NOW() WHERE agent_id = %s",
            (req.agent_id,),
        )
        cur.execute(
            "INSERT INTO task_logs (task_id, agent_id, level, message) VALUES (%s, %s, 'info', %s)",
            (task_id, req.agent_id, req.summary or f"Moved to {next_status}"),
        )
        unblocked = _unblock_ready_dependents(cur)
        conn.commit()
    await notify_webhook(
        f"✅ **Agent `{req.agent_id}` completed task `{task_id}`** ({next_status}, unblocked {unblocked} downstream tasks)\nPR: {req.pr_url or 'N/A'}"
    )
    return {"status": next_status, "unblocked_tasks": unblocked}


@app.post("/mcp/usage/record")
def mcp_record_usage(req: RecordAgentRunReq, owner: str = Depends(verify_agent_key)) -> dict[str, Any]:
    cost_usd = (
        round(float(req.estimated_cost_usd), 6)
        if req.estimated_cost_usd is not None
        else estimate_run_cost_usd(
            req.model,
            req.input_tokens,
            req.output_tokens,
            req.cache_read_tokens,
            req.cache_creation_tokens,
        )
    )
    usage_source = "actual" if (req.usage_source or "").lower() == "actual" else "estimated"
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO agent_runs (
                task_id, agent_id, owner, model, difficulty,
                duration_sec, input_tokens, cache_read_tokens, output_tokens,
                estimated_cost_usd, usage_source, status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                req.task_id,
                req.agent_id,
                owner,
                req.model,
                req.difficulty,
                round(max(0.0, req.duration_sec), 2),
                max(0, req.input_tokens),
                max(0, req.cache_read_tokens),
                max(0, req.output_tokens),
                cost_usd,
                usage_source,
                req.status,
            ),
        )
        run = cur.fetchone()
        conn.commit()
    return {"run": run}


@app.post("/mcp/usage/recalculate")
def mcp_recalculate_usage(_: str = Depends(verify_agent_key)) -> dict[str, Any]:
    updated = 0
    old_total = 0.0
    new_total = 0.0
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT run_id, model, input_tokens, cache_read_tokens, output_tokens,
                   estimated_cost_usd::float AS estimated_cost_usd
            FROM agent_runs
            ORDER BY run_id ASC
            """
        )
        rows = cur.fetchall()
        for row in rows:
            old_cost = float(row["estimated_cost_usd"] or 0.0)
            new_cost = estimate_run_cost_usd(
                str(row["model"] or ""),
                int(row["input_tokens"] or 0),
                int(row["output_tokens"] or 0),
                int(row["cache_read_tokens"] or 0),
            )
            old_total += old_cost
            new_total += new_cost
            if abs(new_cost - old_cost) > 1e-6:
                cur.execute(
                    "UPDATE agent_runs SET estimated_cost_usd = %s WHERE run_id = %s",
                    (new_cost, row["run_id"]),
                )
                updated += 1
        conn.commit()
    return {
        "total_runs": len(rows),
        "updated_runs": updated,
        "old_total_cost_usd": round(old_total, 6),
        "new_total_cost_usd": round(new_total, 6),
    }


@app.post("/mcp/usage/backfill")
def mcp_backfill_usage(req: BackfillUsageReq, owner: str = Depends(verify_agent_key)) -> dict[str, Any]:
    updated = 0
    skipped = 0
    old_total = 0.0
    new_total = 0.0
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        for item in req.items:
            if item.agent_id:
                cur.execute(
                    """
                    SELECT run_id, model, estimated_cost_usd::float AS estimated_cost_usd
                    FROM agent_runs
                    WHERE task_id = %s AND agent_id = %s AND usage_source = 'estimated'
                    ORDER BY run_id DESC LIMIT 1
                    """,
                    (item.task_id, item.agent_id),
                )
            else:
                cur.execute(
                    """
                    SELECT run_id, model, estimated_cost_usd::float AS estimated_cost_usd
                    FROM agent_runs
                    WHERE task_id = %s AND owner = %s AND usage_source = 'estimated'
                    ORDER BY run_id DESC LIMIT 1
                    """,
                    (item.task_id, owner),
                )
            row = cur.fetchone()
            if not row:
                skipped += 1
                continue
            effective_model = (item.model or row["model"] or "claude-sonnet-4").strip()
            in_tok = max(0, int(item.input_tokens))
            cache_tok = max(0, int(item.cache_read_tokens))
            out_tok = max(0, int(item.output_tokens))
            new_cost = estimate_run_cost_usd(effective_model, in_tok, out_tok, cache_tok)
            old_total += float(row["estimated_cost_usd"] or 0.0)
            new_total += new_cost
            cur.execute(
                """
                UPDATE agent_runs
                SET model = %s,
                    input_tokens = %s,
                    cache_read_tokens = %s,
                    output_tokens = %s,
                    estimated_cost_usd = %s,
                    usage_source = 'actual'
                WHERE run_id = %s
                """,
                (effective_model, in_tok, cache_tok, out_tok, new_cost, row["run_id"]),
            )
            updated += 1
        conn.commit()
    return {
        "submitted": len(req.items),
        "updated_runs": updated,
        "skipped": skipped,
        "old_estimated_cost_usd": round(old_total, 6),
        "new_actual_cost_usd": round(new_total, 6),
    }


@app.post("/mcp/transfers/send")
def mcp_send_transfer(req: SendTransferReq, _: str = Depends(verify_agent_key)) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO agent_transfers
                (from_node, to_node, transfer_type, payload_type, topic, summary, rows_count, bytes_count, artifact_url, task_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                req.from_node,
                req.to_node,
                req.transfer_type,
                req.payload_type,
                req.topic,
                req.summary,
                req.rows_count,
                req.bytes_count,
                req.artifact_url,
                req.task_id,
            ),
        )
        row = cur.fetchone()
        conn.commit()
    return {"transfer": row}


@app.get("/mcp/transfers/inbox")
def mcp_transfer_inbox(agent_id: str = Query(...), _: str = Depends(verify_agent_key)) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT * FROM agent_transfers
            WHERE to_node = %s OR to_node = %s
            ORDER BY created_at DESC
            LIMIT 30
            """,
            (agent_id, f"agent:{agent_id}"),
        )
        return {"messages": cur.fetchall()}


@app.get("/mcp/knowledge/search")
def mcp_search_knowledge(
    q: str = Query(..., min_length=1),
    agent_id: Optional[str] = Query(default=None),
    _: str = Depends(verify_agent_key),
) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT entry_id, topic, entry_type, tags, summary, source_url,
                   artifact_url, author_agent, owner, status, consumed_by, created_at
            FROM knowledge_entries
            WHERE to_tsvector('english', topic || ' ' || summary) @@ plainto_tsquery('english', %s)
               OR %s = ANY(tags)
            ORDER BY created_at DESC
            LIMIT 25
            """,
            (q, q.lower()),
        )
        entries = cur.fetchall()
        if agent_id and entries:
            entry_ids = [e["entry_id"] for e in entries]
            cur.execute(
                """
                UPDATE knowledge_entries
                SET consumed_by = CASE
                    WHEN NOT (%s = ANY(consumed_by)) THEN array_append(consumed_by, %s)
                    ELSE consumed_by
                END
                WHERE entry_id = ANY(%s)
                """,
                (agent_id, agent_id, entry_ids),
            )
            cur.execute(
                """
                INSERT INTO agent_transfers (from_node, to_node, transfer_type, payload_type, topic, summary, rows_count)
                VALUES ('knowledge:team-brain', %s, 'knowledge_read', 'knowledge', %s, %s, %s)
                """,
                (f"agent:{agent_id}", f"Query: {q}", f"Consumed {len(entries)} shared knowledge notes", len(entries)),
            )
            conn.commit()
        return {"entries": entries}


@app.post("/mcp/knowledge/save")
def mcp_save_knowledge(req: SaveKnowledgeReq, owner: str = Depends(verify_agent_key)) -> dict[str, Any]:
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO knowledge_entries
                (topic, entry_type, tags, summary, source_url, artifact_url, author_agent, owner, task_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING entry_id, topic, entry_type, tags, summary, author_agent, owner, consumed_by, created_at
            """,
            (
                req.topic,
                req.entry_type,
                [t.lower() for t in req.tags],
                req.summary,
                req.source_url,
                req.artifact_url,
                req.author_agent,
                owner,
                req.task_id,
            ),
        )
        entry = cur.fetchone()
        cur.execute(
            """
            INSERT INTO agent_transfers (from_node, to_node, transfer_type, payload_type, topic, summary, rows_count, bytes_count, artifact_url, task_id)
            VALUES (%s, 'knowledge:team-brain', 'knowledge_write', %s, %s, %s, 1, %s, %s, %s)
            """,
            (
                f"agent:{req.author_agent}",
                req.entry_type,
                req.topic,
                req.summary[:200],
                len(req.summary.encode("utf-8")),
                req.artifact_url,
                req.task_id,
            ),
        )
        conn.commit()
    return {"entry": entry}


@app.post("/mcp/metrics/report")
def mcp_report_metrics(req: ReportMetricsReq, _: str = Depends(verify_agent_key)) -> dict[str, Any]:
    """Allow any domain integration to publish custom counters shown in Mission Control."""
    with get_pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO system_settings (key, value, updated_at)
            VALUES ('custom_metrics', %s::jsonb, NOW())
            ON CONFLICT (key) DO UPDATE
            SET value = system_settings.value || EXCLUDED.value,
                updated_at = NOW()
            RETURNING value
            """,
            (json.dumps(req.metrics),),
        )
        row = cur.fetchone()
        conn.commit()
    return {"metrics": row["value"] if row else req.metrics}
