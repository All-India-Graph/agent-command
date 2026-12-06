"""Unit tests for Agent Command Hub pricing, config, API auth, and Python SDK."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_command.client import AgentCommandClient
from agent_command.worker import BaseWorker, TaskResult
from hub.config import build_default_role_policy, parse_agent_keys
from hub.pricing import estimate_run_cost_usd, normalize_model_name


def test_normalize_model_name():
    assert normalize_model_name("anthropic/claude-sonnet-4-medium") == "claude-sonnet-4"
    assert normalize_model_name("openai/gpt-4o-mini[thinking]") == "gpt-4o-mini"
    assert normalize_model_name("gemini-2.5-pro-high") == "gemini-2.5-pro"


def test_estimate_run_cost_usd():
    # claude-sonnet-4: $3/1M in, $0.30/1M cache read, $15/1M out
    cost = estimate_run_cost_usd("claude-sonnet-4", input_tokens=1_000_000, output_tokens=100_000, cache_read_tokens=500_000)
    assert cost == pytest.approx(3.0 + 1.5 + 0.15, abs=1e-6)

    # Local/free model
    assert estimate_run_cost_usd("ollama/llama3", input_tokens=500_000, output_tokens=100_000) == 0.0

    # Custom pricing override
    custom = {"my-custom-llm": (1.0, 0.1, 4.0)}
    assert estimate_run_cost_usd("my-custom-llm", 1_000_000, 250_000, pricing_table=custom) == pytest.approx(2.0)


def test_parse_agent_keys(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENT_API_KEYS", "alice:key_a, bob : key_b ")
    assert parse_agent_keys() == {"key_a": "alice", "key_b": "bob"}


def test_build_default_role_policy_custom_roles():
    policy = build_default_role_policy(("worker", "qa-bot"))
    assert policy["auto_spawn"] is False
    assert "worker" in policy["roles"]
    assert "qa-bot" in policy["roles"]
    assert policy["roles"]["qa-bot"]["spawnable"] is True


def test_base_worker_run_once_complete_and_usage():
    calls: list[tuple[str, str, Any]] = []

    class FakeClient(AgentCommandClient):
        def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
            calls.append((method, path, body))
            if path == "/mcp/tasks/next":
                return {"task": {"task_id": "11111111-1111-1111-1111-111111111111", "title": "Demo", "difficulty": "easy"}}
            return {"ok": True}

    class DemoWorker(BaseWorker):
        def execute_task(self, task: dict[str, Any]) -> TaskResult:
            self.log(task["task_id"], "working", progress_pct=50)
            return TaskResult(summary="done", model="gpt-4o-mini", input_tokens=1000, output_tokens=200)

    worker = DemoWorker(agent_id="w-1", role="worker", skills=["python"], client=FakeClient("http://test", "k"))
    assert worker.run_once() is True

    paths = [p for _, p, _ in calls]
    assert paths == [
        "/mcp/register_agent",
        "/mcp/tasks/next",
        "/mcp/tasks/11111111-1111-1111-1111-111111111111/log",
        "/mcp/tasks/11111111-1111-1111-1111-111111111111/complete",
        "/mcp/usage/record",
    ]


def test_hub_app_imports_and_auth_check():
    from fastapi.testclient import TestClient
    from hub.main import app

    client = TestClient(app)
    resp = client.get("/mcp/tasks/ready")
    assert resp.status_code == 401
    assert json.loads(resp.text)["detail"] == "Invalid or missing X-API-Key"
