"""Configuration for Agent Command Hub (all settings overridable via env vars)."""

from __future__ import annotations

import json
import os
from typing import Any

APP_NAME = os.getenv("AGENT_COMMAND_NAME", "Agent Command").strip() or "Agent Command"
APP_SUBTITLE = os.getenv("AGENT_COMMAND_SUBTITLE", "multi-agent mission control").strip()
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://agent_command:agent_command_dev@postgres:5432/agent_command",
)
MONTHLY_BUDGET_USD = float(os.getenv("MONTHLY_BUDGET_USD", "50.0"))
NOTIFY_WEBHOOK_URL = os.getenv("NOTIFY_WEBHOOK_URL", "").strip()
STATE_CACHE_TTL_SEC = float(os.getenv("STATE_CACHE_TTL_SEC", "15.0"))

DEFAULT_ROLES: tuple[str, ...] = (
    "worker",
    "researcher",
    "scout",
    "pr-reviewer",
    "scrum",
    "unblocker",
    "optimizer",
)


def parse_agent_keys() -> dict[str, str]:
    """Parse `owner1:key1,owner2:key2` into `{key: owner}`."""
    raw = os.getenv("AGENT_API_KEYS", "admin:dev_key_admin,teammate:dev_key_teammate")
    mapping: dict[str, str] = {}
    for pair in raw.split(","):
        if ":" in pair:
            owner, key = pair.split(":", 1)
            key = key.strip()
            owner = owner.strip()
            if key and owner:
                mapping[key] = owner
    return mapping


def parse_allowed_roles() -> tuple[str, ...]:
    raw = os.getenv("AGENT_ROLES", "").strip()
    if not raw:
        return DEFAULT_ROLES
    roles = tuple(r.strip().lower() for r in raw.split(",") if r.strip())
    return roles or DEFAULT_ROLES


def build_default_role_policy(roles: tuple[str, ...]) -> dict[str, Any]:
    role_defaults: dict[str, dict[str, Any]] = {
        "scrum": {"min": 1, "max": 1, "spawnable": True},
        "worker": {"min": 1, "spawnable": True},
        "unblocker": {"min": 1, "max": 1, "spawnable": True},
        "researcher": {"min": 1, "spawnable": True},
        "scout": {"min": 1, "spawnable": True},
        "pr-reviewer": {"min": 0, "spawnable": False},
        "optimizer": {"min": 0, "spawnable": False},
    }
    merged: dict[str, dict[str, Any]] = {}
    for role in roles:
        merged[role] = dict(role_defaults.get(role, {"min": 0, "spawnable": True}))

    override_raw = os.getenv("DEFAULT_ROLE_POLICY_JSON", "").strip()
    if override_raw:
        try:
            override = json.loads(override_raw)
            if isinstance(override, dict):
                for r, cfg in override.items():
                    if isinstance(cfg, dict):
                        merged[r] = {**merged.get(r, {}), **cfg}
        except json.JSONDecodeError:
            pass

    return {
        "auto_spawn": False,
        "live_window_sec": int(os.getenv("LIVE_WINDOW_SEC", "180")),
        "spawn_cooldown_sec": int(os.getenv("SPAWN_COOLDOWN_SEC", "600")),
        "idle_retire_sec": int(os.getenv("IDLE_RETIRE_SEC", "1800")),
        "roles": merged,
    }
