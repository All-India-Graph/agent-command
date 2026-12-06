#!/usr/bin/env python3
"""Zero-dependency CLI for connecting any AI agent or terminal to Agent Command Hub."""

from __future__ import annotations

import argparse
import json
import sys

from .client import AgentCommandClient, HubError


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agent-command", description="Agent Command — Universal Agent Bridge CLI")
    parser.add_argument("--hub-url", default=None, help="Hub base URL (default: $AGENT_COMMAND_URL or http://localhost:8000)")
    parser.add_argument("--api-key", default=None, help="Agent API key (default: $AGENT_COMMAND_API_KEY)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health", help="Check Hub health")

    reg = sub.add_parser("register", help="Register or heartbeat an agent")
    reg.add_argument("--id", required=True)
    reg.add_argument("--name", required=True)
    reg.add_argument("--role", default="worker")
    reg.add_argument("--skills", default="")

    ct = sub.add_parser("create-task", help="Create a new pipeline task")
    ct.add_argument("--title", required=True)
    ct.add_argument("--desc", default="")
    ct.add_argument("--phase", default="General")
    ct.add_argument("--difficulty", default="medium", choices=["easy", "medium", "hard"])
    ct.add_argument("--skills", default="")
    ct.add_argument("--status", default="ready", choices=["backlog", "ready"])

    rd = sub.add_parser("ready", help="List ready tasks")
    rd.add_argument("--skill", default=None)

    nx = sub.add_parser("next", help="Atomically pull the next matching ready task")
    nx.add_argument("--agent-id", required=True)
    nx.add_argument("--lease-minutes", type=int, default=30)

    cl = sub.add_parser("claim", help="Claim a specific ready task")
    cl.add_argument("--task-id", required=True)
    cl.add_argument("--agent-id", required=True)

    lg = sub.add_parser("log", help="Append execution trace log to a task")
    lg.add_argument("--task-id", required=True)
    lg.add_argument("--agent-id", required=True)
    lg.add_argument("--msg", required=True)
    lg.add_argument("--pct", type=int, default=None)

    bl = sub.add_parser("block", help="Pause a task and request human input")
    bl.add_argument("--task-id", required=True)
    bl.add_argument("--agent-id", required=True)
    bl.add_argument("--question", required=True)

    ub = sub.add_parser("unblock", help="Unblock a task back to ready or done")
    ub.add_argument("--task-id", required=True)
    ub.add_argument("--agent-id", default="human")
    ub.add_argument("--status", default="ready", choices=["ready", "done"])
    ub.add_argument("--note", default=None)

    cp = sub.add_parser("complete", help="Complete a task (or move to pr_review if --pr-url is set)")
    cp.add_argument("--task-id", required=True)
    cp.add_argument("--agent-id", required=True)
    cp.add_argument("--branch", default=None)
    cp.add_argument("--pr-url", default=None)
    cp.add_argument("--summary", default="")

    ks = sub.add_parser("kb-search", help="Search Team Brain (auto-logs read transfer)")
    ks.add_argument("--q", required=True)
    ks.add_argument("--agent-id", default=None)

    kw = sub.add_parser("kb-save", help="Save a finding/gotcha/decision to Team Brain")
    kw.add_argument("--agent-id", required=True)
    kw.add_argument("--topic", required=True)
    kw.add_argument("--summary", required=True)
    kw.add_argument("--type", default="finding", choices=["finding", "gotcha", "schema", "decision"])
    kw.add_argument("--tags", default="")
    kw.add_argument("--source-url", default=None)

    ho = sub.add_parser("handoff", help="Send an agent-to-agent handoff or data transfer event")
    ho.add_argument("--from", dest="from_node", required=True)
    ho.add_argument("--to", dest="to_node", required=True)
    ho.add_argument("--type", default="agent_handoff", choices=["agent_handoff", "data_ingest"])
    ho.add_argument("--payload", default="json")
    ho.add_argument("--topic", required=True)
    ho.add_argument("--summary", default="")
    ho.add_argument("--rows", type=int, default=0)
    ho.add_argument("--bytes", type=int, default=0)

    ib = sub.add_parser("inbox", help="Read incoming transfers for an agent")
    ib.add_argument("--agent-id", required=True)

    us = sub.add_parser("usage", help="Record token usage and cost for an agent run")
    us.add_argument("--agent-id", required=True)
    us.add_argument("--model", required=True)
    us.add_argument("--input-tokens", type=int, default=0)
    us.add_argument("--output-tokens", type=int, default=0)
    us.add_argument("--cache-read-tokens", type=int, default=0)
    us.add_argument("--duration-sec", type=float, default=0.0)
    us.add_argument("--task-id", default=None)

    args = parser.parse_args(argv)
    client = AgentCommandClient(hub_url=args.hub_url, api_key=args.api_key)

    try:
        if args.cmd == "health":
            out = client.health()
        elif args.cmd == "register":
            out = client.register_agent(
                args.id,
                args.name,
                skills=[s.strip() for s in args.skills.split(",") if s.strip()],
                role=args.role,
            )
        elif args.cmd == "create-task":
            out = client.create_task(
                title=args.title,
                description=args.desc,
                phase=args.phase,
                difficulty=args.difficulty,
                required_skills=[s.strip() for s in args.skills.split(",") if s.strip()],
                status=args.status,
            )
        elif args.cmd == "ready":
            out = client.ready_tasks(skill=args.skill)
        elif args.cmd == "next":
            out = client.next_task(args.agent_id, lease_minutes=args.lease_minutes)
        elif args.cmd == "claim":
            out = client.claim_task(args.task_id, args.agent_id)
        elif args.cmd == "log":
            out = client.log_task(args.task_id, args.agent_id, args.msg, progress_pct=args.pct)
        elif args.cmd == "block":
            out = client.block_task(args.task_id, args.agent_id, args.question)
        elif args.cmd == "unblock":
            out = client.unblock_task(args.task_id, agent_id=args.agent_id, next_status=args.status, note=args.note)
        elif args.cmd == "complete":
            out = client.complete_task(
                args.task_id, args.agent_id, summary=args.summary, branch_name=args.branch, pr_url=args.pr_url
            )
        elif args.cmd == "kb-search":
            out = client.kb_search(args.q, agent_id=args.agent_id)
        elif args.cmd == "kb-save":
            out = client.kb_save(
                args.agent_id,
                args.topic,
                args.summary,
                entry_type=args.type,
                tags=[t.strip() for t in args.tags.split(",") if t.strip()],
                source_url=args.source_url,
            )
        elif args.cmd == "handoff":
            out = client.send_transfer(
                args.from_node,
                args.to_node,
                args.topic,
                summary=args.summary,
                transfer_type=args.type,
                payload_type=args.payload,
                rows_count=args.rows,
                bytes_count=args.bytes,
            )
        elif args.cmd == "inbox":
            out = client.inbox(args.agent_id)
        elif args.cmd == "usage":
            out = client.record_usage(
                args.agent_id,
                args.model,
                input_tokens=args.input_tokens,
                output_tokens=args.output_tokens,
                cache_read_tokens=args.cache_read_tokens,
                duration_sec=args.duration_sec,
                task_id=args.task_id,
            )
        else:
            sys.exit(1)
    except HubError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)

    print(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()
