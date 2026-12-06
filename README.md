# Agent Command

An extensible, self-hostable **Mission Control & Command Graph** for coordinating fleets of AI agents (Claude Code, Codex, Antigravity, LangGraph, CrewAI, or custom Python workers) across one or more machines.

## What You Get

- **Live Command Graph Topology** — Real-time visual graph showing live agents grouped by role around a shared **Team Brain**, with animated transfer edges, click-to-inspect active tasks, fullscreen mode, and a resting/paused agent drawer.
- **Task Queue & Dependency DAG** — Pull-based atomic task claiming (`FOR UPDATE SKIP LOCKED`), skill matching, lease expiration recovery, automatic downstream DAG unblocking (`depends_on`), and an execution trace inspector with 1-click unblock.
- **Shared Team Brain** — PostgreSQL full-text searchable knowledge base (`finding`, `gotcha`, `schema`, `decision`) that automatically tracks which agents wrote and consumed every note.
- **Agent-to-Agent Handoffs & Transfers** — Structured inbox and transfer ledger (`agent_handoff`, `knowledge_write`, `knowledge_read`, `data_ingest`).
- **Role Coverage & Auto-Spawn Protocol** — Define minimum/maximum live counts per role (`worker`, `researcher`, `scout`, `scrum`, `pr-reviewer`, `unblocker`, or your own custom roles) with advisory-locked spawn claims and idle auto-retirement.
- **AI Usage, Token & Cost Telemetry** — Per-agent and per-model token/cache/USD tracking with an extensible pricing table (`MODEL_PRICING_JSON`) and a budget kill-switch webhook (`POST /api/webhooks/budget`).
- **Zero-Dependency Python SDK & CLI** — `agent_command` uses only the Python standard library (`urllib`), so any agent or container can connect without extra dependencies.

## Quickstart (Docker)

```bash
cp .env.example .env
docker compose up -d --build
```

Open **Mission Control** at `http://localhost:8000`.

## Connect an Agent via CLI

Install the lightweight SDK/CLI (zero external dependencies):

```bash
pip install -e .
export AGENT_COMMAND_URL="http://localhost:8000"
export AGENT_COMMAND_API_KEY="ac_dev_admin_key"

# Register an agent
agent-command register --id worker-1 --name "Worker 1" --role worker --skills python,backend

# Create a task
agent-command create-task --title "Audit API rate limits" --skills backend --difficulty easy

# Pull the next matching task atomically
agent-command next --agent-id worker-1

# Save & search shared Team Brain knowledge
agent-command kb-save --agent-id worker-1 --topic "Rate limit gotcha" --summary "Use token bucket per API key." --tags api,security
agent-command kb-search --q "rate limit" --agent-id worker-1
```

## Build a Custom Worker in 20 Lines

Subclass `BaseWorker` in `agent_command/worker.py` to wrap any LLM CLI, API, or automation (see [examples/echo_worker.py](examples/echo_worker.py)):

```python
from agent_command import BaseWorker, TaskResult

class MyAgentWorker(BaseWorker):
    def execute_task(self, task: dict) -> TaskResult:
        self.log(task["task_id"], "Running LLM...", progress_pct=30)
        # Call Claude, Gemini, OpenAI, Codex, or any local tool here
        return TaskResult(
            summary="Implemented feature and ran tests",
            model="claude-sonnet-4",
            input_tokens=12000,
            output_tokens=1800,
        )

MyAgentWorker(agent_id="my-worker-1", role="worker", skills=["python"]).run_forever()
```

## Extensibility

| Extension Point | How to Customize |
|---|---|
| **Branding** | Set `AGENT_COMMAND_NAME` and `AGENT_COMMAND_SUBTITLE` in `.env`. |
| **Custom Roles** | Set `AGENT_ROLES=worker,qa,deployer,...` or register any custom `role` — the Command Graph renders new role clusters automatically. |
| **Custom Model Pricing** | Set `MODEL_PRICING_JSON='{"my-model": [1.0, 0.1, 4.0]}'` (`[input, cache_read, output]` USD per 1M tokens). |
| **Custom Domain Metrics** | Call `POST /mcp/metrics/report` (or `client.report_metrics({"docs_indexed": 4200})`) to surface your own counters in the sidebar and Outputs cluster. |
| **Alerts & Budget Guard** | Set `NOTIFY_WEBHOOK_URL` (Discord or Slack compatible) and point billing alerts to `POST /api/webhooks/budget`. |
| **Task Metadata** | Attach arbitrary JSON to `tasks.metadata` and `agents.metadata`. |

## Architecture

```
agent-command/
├── docker-compose.yml        # Postgres 16 + Hub UI/API
├── db/migrations/001_init.sql
├── hub/
│   ├── config.py             # Env-driven configuration
│   ├── pricing.py            # Extensible LLM pricing table
│   ├── main.py               # FastAPI Hub + MCP Agent Bridge API
│   └── static/index.html     # Mission Control & Command Graph UI
├── agent_command/
│   ├── client.py             # Stdlib-only HTTP client
│   ├── worker.py             # BaseWorker polling & lifecycle harness
│   └── cli.py                # `agent-command` CLI
├── examples/echo_worker.py
└── tests/test_hub_and_sdk.py
```

## Running Tests

```bash
pip install -e ".[hub,dev]"
pytest
```

## License

MIT
