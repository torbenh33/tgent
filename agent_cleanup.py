"""Operator CLI for conservative age-based agent cleanup."""
from __future__ import annotations
import argparse, asyncio, json, os
from pathlib import Path

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--older-than-days", type=int, required=True)
    parser.add_argument("--remote", action="store_true", help="clean configured remote service storage")
    parser.add_argument("--apply", action="store_true", help="delete eligible agents (default dry-run)")
    args = parser.parse_args(argv)
    if args.older_than_days < 0: parser.error("--older-than-days must be non-negative")
    if args.remote:
        from remote_agent_adapter import RemoteAgentAdapter
        from remote_agent_config import load_remote_agent_config
        result = RemoteAgentAdapter(load_remote_agent_config()).cleanup_agents(args.older_than_days, dry_run=not args.apply)
    else:
        from agent_controller import AgentController
        project = Path.cwd().resolve()
        state = Path(os.environ.get("TGIT_AGENT_STATE_DIR", Path.home() / ".local/state/tgit-agent"))
        snapshots = Path(os.environ.get("TGIT_AGENT_SNAPSHOT_DIR", project.parent / ".agent-snapshots"))
        controller = AgentController(project_root=project, state_root=state, snapshot_root=snapshots)
        result = asyncio.run(controller.cleanup_agents(args.older_than_days, dry_run=not args.apply))
    print(json.dumps(result, indent=2))

if __name__ == "__main__": main()
