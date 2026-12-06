"""Agent Command — Extensible multi-agent orchestration SDK & CLI."""

from .client import AgentCommandClient, HubError
from .worker import BaseWorker, TaskResult

__all__ = ["AgentCommandClient", "HubError", "BaseWorker", "TaskResult"]
__version__ = "0.1.0"
