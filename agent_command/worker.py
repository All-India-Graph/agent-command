"""Extensible BaseWorker for building custom Agent Command workers in ~20 lines."""

from __future__ import annotations

import logging
import signal
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional

from .client import AgentCommandClient, HubError

logger = logging.getLogger("agent_command.worker")


@dataclass
class TaskResult:
    """Return value from `BaseWorker.execute_task`."""

    summary: str = "Completed"
    branch_name: Optional[str] = None
    pr_url: Optional[str] = None
    blocked_question: Optional[str] = None
    model: Optional[str] = None
    input_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0


class BaseWorker(ABC):
    """Subclass this and implement `execute_task(task)` to connect any LLM or automation."""

    def __init__(
        self,
        agent_id: str,
        display_name: Optional[str] = None,
        role: str = "worker",
        skills: Optional[list[str]] = None,
        client: Optional[AgentCommandClient] = None,
        poll_interval_sec: float = 10.0,
        lease_minutes: int = 30,
    ) -> None:
        self.agent_id = agent_id
        self.display_name = display_name or agent_id
        self.role = role
        self.skills = skills or []
        self.client = client or AgentCommandClient()
        self.poll_interval_sec = poll_interval_sec
        self.lease_minutes = lease_minutes
        self._stop = False
        self._active_task_id: Optional[str] = None

    @abstractmethod
    def execute_task(self, task: dict[str, Any]) -> TaskResult:
        """Execute a claimed task and return a `TaskResult`."""

    def log(self, task_id: str, message: str, progress_pct: Optional[int] = None, level: str = "info") -> None:
        self.client.log_task(task_id, self.agent_id, message, progress_pct=progress_pct, level=level)

    def _install_signal_handlers(self) -> None:
        def _handle(_signum: int, _frame: Any) -> None:
            logger.info("Shutdown signal received; finishing gracefully...")
            self._stop = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle)
            except ValueError:
                pass

    def run_once(self) -> bool:
        """Register heartbeat, pull one task, execute it, and report result. Returns True if work ran."""
        self.client.register_agent(self.agent_id, self.display_name, skills=self.skills, role=self.role)
        try:
            resp = self.client.next_task(self.agent_id, lease_minutes=self.lease_minutes)
        except HubError as exc:
            if exc.status == 423:
                logger.info("Hub or agent is paused (%s)", exc.detail)
                return False
            raise

        task = resp.get("task")
        if not task:
            return False

        task_id = str(task["task_id"])
        self._active_task_id = task_id
        started = time.monotonic()
        try:
            result = self.execute_task(task)
            duration = time.monotonic() - started
            if result.blocked_question:
                self.client.block_task(task_id, self.agent_id, result.blocked_question)
                status = "blocked"
            else:
                self.client.complete_task(
                    task_id,
                    self.agent_id,
                    summary=result.summary,
                    branch_name=result.branch_name,
                    pr_url=result.pr_url,
                )
                status = "completed"
            if result.model or result.input_tokens or result.output_tokens:
                self.client.record_usage(
                    agent_id=self.agent_id,
                    model=result.model or "custom",
                    input_tokens=result.input_tokens,
                    cache_read_tokens=result.cache_read_tokens,
                    output_tokens=result.output_tokens,
                    duration_sec=duration,
                    task_id=task_id,
                    difficulty=str(task.get("difficulty") or "medium"),
                    status=status,
                )
        except Exception as exc:
            logger.exception("Task %s failed", task_id)
            self.client.block_task(task_id, self.agent_id, f"Worker error: {exc}")
        finally:
            self._active_task_id = None
        return True

    def run_forever(self) -> None:
        self._install_signal_handlers()
        self.client.register_agent(self.agent_id, self.display_name, skills=self.skills, role=self.role)
        self.client.release_orphans(self.agent_id, reason="Worker startup recovery")
        logger.info("Worker %s (%s) online and polling %s", self.agent_id, self.role, self.client.hub_url)
        try:
            while not self._stop:
                try:
                    did_work = self.run_once()
                except Exception:
                    logger.exception("Polling cycle error")
                    did_work = False
                if not did_work and not self._stop:
                    time.sleep(self.poll_interval_sec)
        finally:
            if self._active_task_id:
                try:
                    self.client.release_task(self._active_task_id, self.agent_id, reason="Worker shutting down")
                except Exception:
                    pass
