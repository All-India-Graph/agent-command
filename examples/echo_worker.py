"""Minimal example showing how to connect any custom agent or LLM to Agent Command."""

from __future__ import annotations

import logging
import time
from typing import Any

from agent_command import BaseWorker, TaskResult


class EchoWorker(BaseWorker):
    """Replace `execute_task` with your LLM call (Claude, Gemini, OpenAI, Codex, etc.)."""

    def execute_task(self, task: dict[str, Any]) -> TaskResult:
        task_id = str(task["task_id"])
        self.log(task_id, f"Started working on: {task['title']}", progress_pct=25)
        time.sleep(1.0)
        self.log(task_id, "Finished processing task", progress_pct=90)
        return TaskResult(
            summary=f"Handled '{task['title']}' via EchoWorker",
            model="local",
            input_tokens=150,
            output_tokens=60,
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    worker = EchoWorker(
        agent_id="demo-worker-1",
        display_name="Demo Worker 1",
        role="worker",
        skills=["python", "general"],
        poll_interval_sec=5.0,
    )
    worker.run_forever()
