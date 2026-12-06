"""Zero-dependency HTTP client for Agent Command Hub."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional


class HubError(RuntimeError):
    """Raised when the Agent Command Hub returns a non-2xx HTTP status."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


class AgentCommandClient:
    """Thin, stdlib-only client for any agent or automation talking to Agent Command Hub."""

    def __init__(
        self,
        hub_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 20.0,
    ) -> None:
        self.hub_url = (hub_url or os.getenv("AGENT_COMMAND_URL", "http://localhost:8000")).rstrip("/")
        self.api_key = api_key if api_key is not None else os.getenv("AGENT_COMMAND_API_KEY", "")
        self.timeout = timeout

    def request(self, method: str, path: str, body: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        url = f"{self.hub_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="ignore")
            raise HubError(exc.code, detail) from exc

    # --- Health & State ---
    def health(self) -> dict[str, Any]:
        return self.request("GET", "/health")

    def state(self) -> dict[str, Any]:
        return self.request("GET", "/api/state")

    # --- Agent Lifecycle ---
    def register_agent(
        self,
        agent_id: str,
        display_name: str,
        skills: Optional[list[str]] = None,
        role: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "agent_id": agent_id,
            "display_name": display_name,
            "skills": skills or [],
            "metadata": metadata or {},
        }
        if role:
            payload["role"] = role
        return self.request("POST", "/mcp/register_agent", payload)

    def roles(self) -> dict[str, Any]:
        return self.request("GET", "/mcp/roles")

    def should_retire(self, agent_id: str) -> dict[str, Any]:
        return self.request("GET", f"/mcp/agents/{urllib.parse.quote(agent_id)}/should_retire")

    # --- Tasks ---
    def create_task(
        self,
        title: str,
        description: str = "",
        phase: str = "General",
        difficulty: str = "medium",
        required_skills: Optional[list[str]] = None,
        depends_on: Optional[list[str]] = None,
        status: str = "ready",
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            "/api/tasks",
            {
                "title": title,
                "description": description,
                "phase": phase,
                "difficulty": difficulty,
                "required_skills": required_skills or [],
                "depends_on": depends_on or [],
                "status": status,
                "metadata": metadata or {},
            },
        )

    def ready_tasks(self, skill: Optional[str] = None) -> dict[str, Any]:
        q = f"?skill={urllib.parse.quote(skill)}" if skill else ""
        return self.request("GET", f"/mcp/tasks/ready{q}")

    def next_task(self, agent_id: str, lease_minutes: int = 30) -> dict[str, Any]:
        return self.request("POST", "/mcp/tasks/next", {"agent_id": agent_id, "lease_minutes": lease_minutes})

    def claim_task(self, task_id: str, agent_id: str, lease_minutes: int = 30) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/mcp/tasks/{task_id}/claim",
            {"agent_id": agent_id, "lease_minutes": lease_minutes},
        )

    def release_task(self, task_id: str, agent_id: str, reason: str = "Released") -> dict[str, Any]:
        return self.request("POST", f"/mcp/tasks/{task_id}/release", {"agent_id": agent_id, "reason": reason})

    def release_orphans(self, agent_id: str, reason: str = "Startup recovery") -> dict[str, Any]:
        return self.request("POST", "/mcp/tasks/release_orphans", {"agent_id": agent_id, "reason": reason})

    def log_task(
        self,
        task_id: str,
        agent_id: str,
        message: str,
        progress_pct: Optional[int] = None,
        level: str = "info",
        artifact_url: Optional[str] = None,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/mcp/tasks/{task_id}/log",
            {
                "agent_id": agent_id,
                "level": level,
                "message": message,
                "progress_pct": progress_pct,
                "artifact_url": artifact_url,
            },
        )

    def block_task(self, task_id: str, agent_id: str, question: str) -> dict[str, Any]:
        return self.request("POST", f"/mcp/tasks/{task_id}/block", {"agent_id": agent_id, "question": question})

    def unblock_task(
        self,
        task_id: str,
        agent_id: str = "human",
        next_status: str = "ready",
        note: Optional[str] = None,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/mcp/tasks/{task_id}/unblock",
            {"agent_id": agent_id, "next_status": next_status, "note": note},
        )

    def complete_task(
        self,
        task_id: str,
        agent_id: str,
        summary: str = "",
        branch_name: Optional[str] = None,
        pr_url: Optional[str] = None,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/mcp/tasks/{task_id}/complete",
            {
                "agent_id": agent_id,
                "branch_name": branch_name,
                "pr_url": pr_url,
                "summary": summary,
            },
        )

    # --- Team Brain (Shared Knowledge) ---
    def kb_search(self, query: str, agent_id: Optional[str] = None) -> dict[str, Any]:
        q = f"?q={urllib.parse.quote(query)}"
        if agent_id:
            q += f"&agent_id={urllib.parse.quote(agent_id)}"
        return self.request("GET", f"/mcp/knowledge/search{q}")

    def kb_save(
        self,
        agent_id: str,
        topic: str,
        summary: str,
        entry_type: str = "finding",
        tags: Optional[list[str]] = None,
        source_url: Optional[str] = None,
        artifact_url: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            "/mcp/knowledge/save",
            {
                "author_agent": agent_id,
                "topic": topic,
                "summary": summary,
                "entry_type": entry_type,
                "tags": tags or [],
                "source_url": source_url,
                "artifact_url": artifact_url,
                "task_id": task_id,
            },
        )

    # --- Agent Transfers / Handoffs ---
    def send_transfer(
        self,
        from_node: str,
        to_node: str,
        topic: str,
        summary: str = "",
        transfer_type: str = "agent_handoff",
        payload_type: str = "json",
        rows_count: int = 0,
        bytes_count: int = 0,
        artifact_url: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            "/mcp/transfers/send",
            {
                "from_node": from_node,
                "to_node": to_node,
                "transfer_type": transfer_type,
                "payload_type": payload_type,
                "topic": topic,
                "summary": summary,
                "rows_count": rows_count,
                "bytes_count": bytes_count,
                "artifact_url": artifact_url,
                "task_id": task_id,
            },
        )

    def inbox(self, agent_id: str) -> dict[str, Any]:
        return self.request("GET", f"/mcp/transfers/inbox?agent_id={urllib.parse.quote(agent_id)}")

    # --- Usage & Custom Metrics ---
    def record_usage(
        self,
        agent_id: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        duration_sec: float = 0.0,
        task_id: Optional[str] = None,
        difficulty: str = "medium",
        status: str = "completed",
        usage_source: str = "actual",
        estimated_cost_usd: Optional[float] = None,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            "/mcp/usage/record",
            {
                "agent_id": agent_id,
                "task_id": task_id,
                "model": model,
                "difficulty": difficulty,
                "duration_sec": duration_sec,
                "input_tokens": input_tokens,
                "cache_read_tokens": cache_read_tokens,
                "output_tokens": output_tokens,
                "estimated_cost_usd": estimated_cost_usd,
                "usage_source": usage_source,
                "status": status,
            },
        )

    def report_metrics(self, metrics: dict[str, int | float]) -> dict[str, Any]:
        return self.request("POST", "/mcp/metrics/report", {"metrics": metrics})
