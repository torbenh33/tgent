"""MCP management server for sandboxed project agents."""

from __future__ import annotations

import asyncio
import importlib
import os
import mailbox
import email.message
import email.utils
import json
import subprocess
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from agent_controller import AgentController
from agent_sandbox import SandboxPolicy
from llm import LLMClient
from remote_agent_adapter import RemoteAgentAdapter
from remote_agent_config import RemoteAgentConfigError, load_remote_agent_config

mcp = FastMCP("tgit-agent-controller")

_PROJECT_ROOT = Path.cwd().resolve()
_STATE_ROOT = Path(
    os.environ.get("TGIT_AGENT_STATE_DIR")
    or Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "tgit-agent"
).expanduser()
def _snapshot_root() -> Path:
    """Use the remote deployment layout for local snapshots unless overridden."""
    configured = os.environ.get("TGIT_AGENT_SNAPSHOT_DIR")
    if configured:
        return Path(configured).expanduser()
    try:
        return Path(load_remote_agent_config().snapshots_dir).expanduser()
    except RemoteAgentConfigError:
        # Local mode remains usable without the optional remote deployment TOML.
        return Path.home() / "tgent-deploy" / "snapshots"


_SNAPSHOT_ROOT = _snapshot_root()
_LLM_CONFIG = os.environ.get(
    "TGIT_AGENT_LLM_CONFIG", str(Path.home() / ".config" / "tgent" / "config.toml")
)
_CONTROLLER: AgentController | None = None
_LLM: LLMClient | None = None
_REMOTE_ADAPTER: RemoteAgentAdapter | None = None


def _git(repo: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)


@mcp.tool()
async def setup_agent_submission_remote(repo_path: str = ".") -> dict[str, Any]:
    """Configure the submission remote for the active local or remote agent store."""
    repo = repo_path.strip() if isinstance(repo_path, str) else ""
    repo = repo or "."
    adapter = _remote_adapter()
    remote_name = "tgit-submissions" if adapter is not None else "tgit-local-submissions"
    if adapter is not None:
        try:
            project_path = os.path.realpath(repo)
            remote_path = adapter.get_project_repository(project_path)
            if not remote_path.startswith("/") or os.path.basename(remote_path) != "root":
                return {"status": "error", "message": "Remote project repository path is not an absolute root-layout path."}
            project_mirror_dir = os.path.dirname(remote_path)
            ssh_host = adapter.config.ssh_host
        except Exception as exc:
            return {"status": "error", "message": str(exc)}
    else:
        try:
            from remote_agent_adapter import _project_name
            project_name = _project_name(Path(repo).resolve())
            local_mirror = Path(_STATE_ROOT) / "project-mirrors" / project_name / "root"
            if local_mirror.is_symlink() or not local_mirror.is_dir():
                raise RuntimeError("Managed local project mirror is unavailable")
            remote_path = str(local_mirror)
            project_mirror_dir = os.path.dirname(remote_path)
            ssh_host = ""
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def configure(target_repo: str, expected_url: str, expected_refspec: str) -> dict[str, Any] | None:
        def git(args: list[str]) -> subprocess.CompletedProcess[str]:
            return _git(target_repo, args)
        existing = git(["remote", "get-url", remote_name])
        if existing.returncode:
            remotes = git(["remote"])
            if remotes.returncode or remote_name in remotes.stdout.split():
                return {"status": "error", "message": "Failed to inspect existing submission remote.", "stderr": remotes.stderr or existing.stderr}
            added = git(["remote", "add", remote_name, expected_url])
            if added.returncode:
                return {"status": "error", "message": "Failed to configure submission remote.", "stderr": added.stderr}
        elif existing.stdout.strip() != expected_url:
            return {"status": "error", "message": f"Remote {remote_name!r} already points to a different repository; refusing to overwrite it.", "existing_url": existing.stdout.strip(), "expected_url": expected_url}
        refspecs = git(["config", "--get-all", f"remote.{remote_name}.fetch"])
        current = refspecs.stdout.splitlines() if refspecs.returncode == 0 else []
        default_refspec = f"+refs/heads/*:refs/remotes/{remote_name}/*"
        if current and current not in ([expected_refspec], [default_refspec]):
            return {"status": "error", "message": f"Remote {remote_name!r} has conflicting fetch refspecs; refusing to overwrite them.", "refspecs": current}
        configured = git(["config", "--replace-all", f"remote.{remote_name}.fetch", expected_refspec])
        if configured.returncode:
            return {"status": "error", "message": "Failed to configure submission refspec.", "stderr": configured.stderr}
        return None

    try:
        import remote_agent_adapter
        base = await asyncio.to_thread(_git, repo, ["rev-parse", "--verify", "HEAD^{commit}"])
        if base.returncode:
            return {"status": "error", "message": "Failed to resolve project commit for submodule validation.", "stderr": base.stderr}
        modules = remote_agent_adapter.validate_submodule_layout(repo, base.stdout.strip()) if adapter is not None else []
        refspec = f"+refs/agent-submissions/*:refs/remotes/{remote_name}/agent-submissions/*"
        if adapter is None:
            expected_url = remote_path
        else:
            expected_url = f"{ssh_host}:{remote_path}"
        error = configure(repo, expected_url, refspec)
        if error:
            return error
        for module_path, target_name, _checkout, _pinned in modules:
            module_repo = os.path.join(repo, module_path)
            module_remote = os.path.join(project_mirror_dir, target_name)
            error = configure(module_repo, f"{ssh_host}:{module_remote}", refspec)
            if error:
                return error
        return {"status": "ok", "repo_path": repo, "remote": remote_name, "url": expected_url, "submodules_configured": len(modules)}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


@mcp.tool()
async def list_agent_submissions(agent_id: str | None = None) -> dict[str, Any]:
    """List immutable submissions in the active local or remote agent store."""
    remote = _remote_adapter()
    try:
        if remote is not None:
            agents_result = await asyncio.to_thread(remote.list_agents)
            agents = agents_result.get("agents", []) if isinstance(agents_result, dict) else agents_result
            ids = [agent_id] if agent_id else [item["agent_id"] for item in agents]
            records = []
            for identity in ids:
                versions = await asyncio.to_thread(remote.list_submissions, identity) if hasattr(remote, "list_submissions") else []
                for version in versions:
                    try:
                        meta = await asyncio.to_thread(remote.get_submission, identity, version)
                    except Exception:
                        continue
                    records.append({"agent_id": identity, "version": version, "submitted_head": meta.get("submitted_head"), "ref": meta.get("ref")})
            return {"status": "ok", "submissions": records}
        root = Path(_STATE_ROOT) / "submissions"
        ids = [agent_id] if agent_id else ([p.name for p in root.iterdir() if p.is_dir()] if root.is_dir() else [])
        records = []
        for identity in ids:
            folder = root / identity
            for path in sorted(folder.glob("v*.json")) if folder.is_dir() else []:
                try:
                    meta = json.loads(path.read_text(encoding="utf-8"))
                    records.append({"agent_id": identity, "version": meta["version"], "submitted_head": meta.get("commit_id"), "ref": meta.get("ref")})
                except (OSError, ValueError, KeyError):
                    continue
        return {"status": "ok", "submissions": records}
    except Exception as exc:
        return {"status": "error", "message": str(exc), "submissions": []}


@mcp.tool()
async def merge_agent_submission(agent_id: str, version: int = 1, repo_path: str = ".") -> dict[str, Any]:
    """Merge a clean-checkout submission from the active local or remote store."""
    if not isinstance(agent_id, str) or not agent_id.strip() or type(version) is not int or version < 1:
        return {"status": "error", "message": "agent_id and positive version are required."}
    repo = repo_path.strip() if isinstance(repo_path, str) else ""
    if not repo:
        return {"status": "error", "message": "repo_path must be provided."}
    status = await asyncio.to_thread(_git, repo, ["status", "--porcelain=v1", "--untracked-files=all"])
    if status.returncode or status.stdout.strip():
        return {"status": "error", "message": "Repository must be clean before merging."}
    remote = _remote_adapter()
    try:
        if remote is not None:
            metadata = await asyncio.to_thread(remote.get_submission, agent_id, version)
            ref = metadata.get("ref")
            fetch_remote, target_ref = "tgit-submissions", f"refs/remotes/tgit-submissions/agent-submissions/{agent_id}-v{version}"
        else:
            controller = _controller()
            registered = controller.store.get_metadata(agent_id)
            mirror = Path(registered["project_mirror"])
            if mirror.is_symlink() or not mirror.is_dir():
                raise RuntimeError("Registered local project mirror is unavailable")
            path = Path(_STATE_ROOT) / "submissions" / agent_id / f"v{version}.json"
            if path.is_symlink() or not path.is_file():
                raise RuntimeError("Submission version metadata is missing")
            metadata = json.loads(path.read_text(encoding="utf-8"))
            metadata["submitted_head"] = metadata.get("commit_id")
            ref = metadata.get("ref")
            fetch_remote, target_ref = str(mirror), f"refs/agent-submissions/{agent_id}-v{version}"
        expected_id = f"{agent_id}-v{version}"
        if metadata.get("submission_id") != expected_id or ref != f"refs/agent-submissions/{agent_id}/v{version}":
            raise RuntimeError("Submission identity/ref mismatch")
        if remote is not None and not isinstance(metadata.get("submitted_head"), str):
            raise RuntimeError("Submission metadata has no submitted head")
        fetched = await asyncio.to_thread(_git, repo, ["fetch", "--no-tags", fetch_remote, f"{ref}:{target_ref}"])
        if fetched.returncode:
            raise RuntimeError(f"Failed to fetch submission ref: {fetched.stderr.strip()}")
        head = await asyncio.to_thread(_git, repo, ["rev-parse", "--verify", f"{target_ref}^{{commit}}"])
        if head.returncode or head.stdout.strip() != metadata.get("submitted_head"):
            raise RuntimeError("Fetched submission head does not match metadata")
        merged = await asyncio.to_thread(_git, repo, ["merge", "--no-edit", head.stdout.strip()])
        if merged.returncode:
            return {"status": "error", "message": "Merge conflict; recover with git merge --abort (or resolve and commit).", "stderr": merged.stderr, "stdout": merged.stdout, "merge_started": True}
        if remote is None:
            controller = _controller()
            try:
                await controller.stop_agent(agent_id)
                await controller.acknowledge_submitted_patch_applied(agent_id)
            except Exception:
                pass
        else:
            try:
                await asyncio.to_thread(remote.stop, agent_id)
                await acknowledge_agent_patch_applied(agent_id)
            except Exception:
                pass
        return {"status": "ok", "repo_path": repo, "merged_head": head.stdout.strip()}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def _get_llm() -> LLMClient:
    global _LLM
    if _LLM is None:
        _LLM = LLMClient(_LLM_CONFIG)
    return _LLM


async def _submit_patch(snapshot: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Use the shared service Git publication implementation for local sessions."""
    from remote_agent_service import publish_submission

    agent_id = params["agent_id"]
    metadata = _controller().store.get_metadata(agent_id)
    if Path(metadata["snapshot_project"]).resolve() != Path(snapshot.project_root).resolve():
        raise RuntimeError("Submission work repository does not match registered agent metadata")
    return publish_submission(
        {**params, "_project_mirror": metadata["project_mirror"], "_work_repository": metadata["work_repository"]},
        state_dir=Path(_STATE_ROOT),
        project_root_dir=Path(_STATE_ROOT) / "project-mirrors",
    )

def _remote_adapter() -> RemoteAgentAdapter | None:
    """Load remote deployment settings only when remote mode is enabled."""
    global _REMOTE_ADAPTER
    if os.environ.get("TGIT_AGENT_REMOTE", "").casefold() not in {"1", "true", "yes"}:
        return None
    if _REMOTE_ADAPTER is None:
        _REMOTE_ADAPTER = RemoteAgentAdapter(load_remote_agent_config())
    return _REMOTE_ADAPTER


def _controller() -> AgentController:
    global _CONTROLLER
    if _CONTROLLER is None:
        _CONTROLLER = AgentController(
            project_root=_PROJECT_ROOT,
            state_root=_STATE_ROOT,
            snapshot_root=_SNAPSHOT_ROOT,
            model_callback=_get_llm().model_callback,
            patch_submit_callback=_submit_patch,
            sandbox_policy=SandboxPolicy(),
            max_model_calls=int(os.environ.get("TGIT_AGENT_MAX_MODEL_CALLS", "200")),
            max_runtime_seconds=int(os.environ.get("TGIT_AGENT_MAX_RUNTIME_SECONDS", "43200")),
        )
    return _CONTROLLER


@mcp.tool()
async def start_agent(request: dict[str, Any]) -> dict[str, Any]:
    """Start an isolated agent for the controller's current Git project.

    Request schema: {"schema_version": 1, "task": "...", "name": "optional label",
    "history": [], "limits": {"max_model_calls": 200, "max_runtime_seconds": 43200}}.
    The project root is the directory from which this MCP server was launched.
    """
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.start, _PROJECT_ROOT, request)
    return await _controller().start_agent(request)


@mcp.resource("agent://status")
async def agent_status_default_resource() -> list[dict[str, Any]]:
    """List agents with names and statuses for a quick operator overview."""
    return await list_remote_agents()


@mcp.resource("agent://status/{agent_id}")
async def agent_status_resource(agent_id: str) -> dict[str, Any]:
    """Convenient read-only resource for one agent's controller status."""
    return await get_agent_status(agent_id)


@mcp.resource("agents://")
async def agents_resource() -> list[dict[str, Any]]:
    """Convenient read-only resource listing agent names and lifecycle status."""
    return await list_remote_agents()


@mcp.tool()
async def list_remote_agents() -> list[dict[str, Any]]:
    """List all agents managed by the local or remote controller."""
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.list_agents)
    return await _controller().list_agents()


def _patch_decision_matches(agent: dict[str, Any]) -> bool:
    head = agent.get("submitted_head")
    return bool(head) and (
        (agent.get("patch_applied_acknowledgement") or {}).get("submitted_head") == head
        or (agent.get("patch_rejection") or {}).get("submitted_head") == head
    )


@mcp.tool()
async def list_agents_requiring_attention() -> list[dict[str, Any]]:
    """List agents awaiting review/commands or carrying submitted patches."""
    remote = _remote_adapter()
    agents = await asyncio.to_thread(remote.list_agents) if remote is not None else await _controller().list_agents_requiring_attention()
    if remote is not None:
        agents = [a for a in agents if (a.get("submitted_head") and not _patch_decision_matches(a)) or a.get("state") in {"awaiting_review", "halted"} or a.get("stop_reason") == "awaiting_command"]
        agents = [{**a, "requires_attention": True, "attention_reasons": (["submitted_patch"] if a.get("submitted_head") and not _patch_decision_matches(a) else []) + ([a["state"]] if a.get("state") in {"awaiting_review", "halted"} else []) + (["awaiting_command"] if a.get("stop_reason") == "awaiting_command" else [])} for a in agents]
    return agents

@mcp.tool()
async def acknowledge_agent_patch_applied(agent_id: str) -> dict[str, Any]:
    """Explicitly acknowledge an inactive agent's submitted patch as already applied.

    Preserves submitted_head and all patch/review artifacts while unlocking reaping.
    This operation does not apply or verify the patch.
    """
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.acknowledge_patch_applied, agent_id)
    return await _controller().acknowledge_submitted_patch_applied(agent_id)


@mcp.tool()
async def nack_agent_patch(agent_id: str, reason: str | None = None) -> dict[str, Any]:
    """Record operator rejection of an inactive submitted patch; does not apply it."""
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.nack_patch, agent_id, reason)
    return await _controller().reject_submitted_patch(agent_id, reason)


@mcp.tool()
async def reap_agents(agent_ids: list[str]) -> dict[str, Any]:
    """Bulk reap stopped/failed agents without submitted patches; exclusions are reported."""
    remote = _remote_adapter()
    if remote is None:
        return await _controller().reap_agents(agent_ids)
    return await asyncio.to_thread(remote.reap_agents, agent_ids)


@mcp.tool()
async def get_agent_status(agent_id: str) -> dict[str, Any]:
    """Return persisted metadata; agent_id may be a unique hexadecimal SHA prefix."""
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.status, agent_id)
    return await _controller().get_status(agent_id)


@mcp.tool()
async def get_agent_log(agent_id: str, max_bytes: int = 65536) -> dict[str, Any]:
    """Return the bounded tail of a worker's captured stderr log."""
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.logs, agent_id, max_bytes=max_bytes)
    return await _controller().get_agent_log(agent_id, max_bytes=max_bytes)


@mcp.tool()
async def get_agent_history(agent_id: str) -> list[dict[str, Any]]:
    """Return the complete conversation; use only for debugging when specifically instructed.

    For normal usage, call summarize_agent_history instead: complete history can clog context.
    agent_id may be a unique hexadecimal SHA prefix.
    """
    remote = _remote_adapter()
    if remote is not None:
        result = await asyncio.to_thread(remote.history, agent_id)
        return result["messages"]
    return await _controller().get_history(agent_id)


@mcp.tool()
async def summarize_agent_history(agent_id: str) -> str:
    """Summarize using the controller-side LLM (remote service LLM in remote mode)."""
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.summarize_history, agent_id)
    controller = _controller()
    cached = controller.store.get_cached_summary(agent_id)
    if cached is not None:
        return cached
    history = await controller.get_history(agent_id)
    import json
    prompt_history = json.dumps(history[-200:], ensure_ascii=False)[-100_000:]
    response = await _get_llm().model_callback({"messages": [
        {"role": "system", "content": "Summarize this coding agent conversation for an operator: task, key actions and decisions, outcome, unresolved issues, and evidence. Be concise and distinguish facts from uncertainty."},
        {"role": "user", "content": prompt_history},
    ], "max_tokens": 1200})
    try:
        content = response["choices"][0]["message"]["content"]
        if not isinstance(content, str): raise TypeError("content is not text")
        controller.store.cache_summary(agent_id, content)
        return content
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("LLM returned an invalid conversation summary response") from exc

@mcp.tool()
async def continue_agent(agent_id: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Append messages to a live waiting agent, or recover an inactive halted/stopped agent as a new child from its saved history and project snapshot.

    Inactive agents with submitted patches, awaiting_review/review_received, failed,
    or reaped states cannot be recovered; use review workflows for submitted work.
    """
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.continue_agent, agent_id, messages, _PROJECT_ROOT)
    return await _controller().continue_agent(agent_id, messages)


@mcp.tool()
async def get_agent_tools(agent_id: str) -> dict[str, Any]:
    """List all discovered project MCP tools/resources and their enabled status."""
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.get_agent_tools, agent_id)
    return await _controller().get_agent_tools(agent_id)


@mcp.tool()
async def set_agent_tools(agent_id: str, tools: list[str]) -> dict[str, Any]:
    """Enable project MCP modules for a live agent (operator-only controller tool).

    Supply module stems such as ["mcp_example"]. Workers cannot invoke this API.
    """
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.set_agent_tools, agent_id, tools)
    return await _controller().set_agent_tools(agent_id, tools)


@mcp.tool()
async def stop_agents() -> dict[str, Any]:
    """Stop eligible workers system-wide with per-agent outcomes."""
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.stop_agents)
    return await _controller().stop_agents()


@mcp.tool()
async def restart_agents(agent_ids: list[str]) -> dict[str, Any]:
    """Restart eligible stopped agents as children preserving saved task/history."""
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.restart_agents, agent_ids)
    return await _controller().restart_agents(agent_ids)


@mcp.tool()
async def stop_agent(agent_id: str) -> dict[str, Any]:
    """Stop worker by full ID or unique hexadecimal SHA prefix."""
    remote = _remote_adapter()
    if remote is not None:
        return await asyncio.to_thread(remote.stop, agent_id)
    return await _controller().stop_agent(agent_id)



def _notify_halted_patch(agent: dict[str, Any], result: dict[str, Any], review_module: Any) -> None:
    """Deliver a concise operator notice through the lifecycle list inbox."""
    paths = review_module.DEFAULT_PATHS
    message = email.message.EmailMessage()
    agent_id = str(result.get("agent_id", "unknown"))
    name = agent.get("name") or agent_id
    state = agent.get("state", "unknown")
    head = result.get("submitted_head") or "not reported"
    base = result.get("base") or "not reported"
    series = result.get("series_id") or f"remote-{agent_id}"
    reply_to = os.environ.get("TGIT_REVIEW_REPLY_TO", "agent <agent@localhost>").strip()
    if not reply_to or "\n" in reply_to or "\r" in reply_to:
        raise ValueError("TGIT_REVIEW_REPLY_TO must be a valid single-line identity")
    message["From"] = reply_to
    message["Reply-To"] = reply_to
    message["To"] = os.environ.get("USER", "operator")
    message["Date"] = email.utils.formatdate(localtime=True)
    message["Message-ID"] = f"<tgit-halted-patch-{agent_id}-{result.get('submitted_head') or result.get('series_id', 'unknown')}@localhost>"
    message["Subject"] = f"[tgit-agent] Patch ready for halted agent {agent_id}"
    message.set_content(
        f"A new remote patch was imported for an inactive agent.\n\n"
        f"Agent: {name} ({agent_id})\nState: {state}\n"
        f"Review series: {series}\nSubmitted head: {head}\nBase: {base}\n\n"
        "Review the imported series before applying it. Submitted-patch agents "
        "cannot be continued directly. After review, use start_agent for further "
        "work; continue_agent is available only for eligible halted/stopped agents "
        "without a submitted patch.\n"
    )
    review_module._deliver_messages_to_maildirs([message], paths)


async def _fetch_pending_agent_mail() -> dict[str, Any]:
    """Import remote patch provenance and route lifecycle/patch mail via list inbox."""
    remote = _remote_adapter()
    if remote is None:
        return {"status": "error", "message": "Remote review requires remote mode.", "agents": []}
    try:
        pending = await asyncio.to_thread(remote.fetch_pending_agent_mail)
        patches = pending["submissions"]
        items = pending.get("items", [])
    except Exception as err:
        return {"status": "error", "message": str(err), "agents": []}
    if not patches and not pending["events"]:
        return {"status": "ok", "submissions": [], "events": []}
    results: list[dict[str, Any]] = []
    review_module = importlib.import_module("mcp_tgit_review")
    import hashlib
    for metadata in patches:
        agent_id = metadata.get("agent_id")
        if not isinstance(agent_id, str):
            continue
        try:
            if metadata.get("error"):
                raise ValueError(metadata["error"])
            serialized = metadata.get("mbox")
            if not isinstance(serialized, str) or not serialized:
                raise ValueError("Remote submission returned no serialized mbox")
            raw = serialized.encode("utf-8", "surrogateescape")
            version = metadata.get("version", 1)
            if type(version) is not int or version < 1:
                raise ValueError("Remote submission returned an invalid declared version")
            imported = await asyncio.to_thread(
                review_module.import_patch_series, raw,
                base=metadata.get("base_commit"), submitted_head=metadata.get("submitted_head"),
                repo_path=str(_PROJECT_ROOT), series_id=f"remote-{agent_id}-v{version}",
                redeliver_existing=False, submission_version=1,
            )
            imported = {**imported, "agent_id": agent_id, "version": version}
            if imported.get("status") == "ok" and not imported.get("idempotent"):
                # The importer delivered this new submitted version. Do not
                # redeliver an already-imported immutable version on every fetch.
                imported["maildir_delivered"] = True
            if imported.get("status") == "ok" and not imported.get("idempotent") and metadata.get("state") == "halted":
                await asyncio.to_thread(_notify_halted_patch, {"agent_id": agent_id, "state": "halted"}, imported, review_module)
            results.append(imported)
        except Exception as err:
            results.append({"agent_id": agent_id, "status": "error", "message": str(err)})
    event_results = []
    for event in pending["events"]:
        try:
            if event.get("error"):
                raise ValueError(event["error"])
            message = email.message_from_string(event["message"])
            paths = review_module.DEFAULT_PATHS
            review_module._deliver_messages_to_maildirs([message], paths)
            await asyncio.to_thread(remote.acknowledge_event_mail, event["event_id"], message.get("Message-ID", ""))
            event_results.append({"event_id": event["event_id"], "status": "ok"})
        except Exception as err:
            event_results.append({"event_id": event.get("event_id"), "status": "error", "message": str(err)})
    for item in items:
        try:
            if item.get("kind") == "patch":
                match = next((patch for patch in patches if patch.get("agent_id") == item.get("agent_id") and patch.get("version") == item.get("version")), None)
                if match is None or match.get("status") != "ok":
                    raise RuntimeError("Patch validation/import did not complete successfully")
            raw = item.get("message")
            if not isinstance(raw, str):
                raise ValueError("Remote inbox item has no serialized message")
            message = email.message_from_bytes(raw.encode("utf-8", "surrogateescape"))
            paths = review_module.DEFAULT_PATHS
            if item.get("kind") == "patch":
                # Patch mbox importer has already validated and materialized this version;
                # insertion is idempotent by Message-ID in both local destinations.
                review_module._deliver_messages_to_maildirs([message], paths)
            else:
                review_module._deliver_messages_to_maildirs([message], paths)
            await asyncio.to_thread(remote.acknowledge_mail_item, item["item_id"])
            event_results.append({"item_id": item["item_id"], "status": "ok"})
        except Exception as err:
            event_results.append({"item_id": item.get("item_id"), "status": "error", "message": str(err)})
    failures = any(item.get("status") == "error" for item in results + event_results)
    return {"status": "partial" if failures else "ok", "submissions": results, "events": event_results}


_MAIL_PUMP_LOCK = asyncio.Lock()
_MAIL_QUEUE_LIMIT = 100
_MAIL_QUEUE_PATH = _STATE_ROOT / "remote-agent-mail-results.json"


def _load_mail_results() -> list[dict[str, Any]]:
    try:
        import json
        value = json.loads(_MAIL_QUEUE_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value, list) else []
    except (OSError, ValueError):
        return []


def _store_mail_results(results: list[dict[str, Any]]) -> None:
    import json
    _MAIL_QUEUE_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = _MAIL_QUEUE_PATH.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(results[-_MAIL_QUEUE_LIMIT:], stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, _MAIL_QUEUE_PATH)


async def _pump_remote_agent_mail() -> dict[str, Any]:
    """Fetch and deliver remote mail, retaining results until an MCP caller drains them."""
    async with _MAIL_PUMP_LOCK:
        result = await _fetch_pending_agent_mail()
        # Avoid queuing empty polls. Failures are retained so transport errors are visible.
        if result.get("status") != "ok" or result.get("submissions") or result.get("events"):
            queue = _load_mail_results()
            queue.append(result)
            _store_mail_results(queue)
        return result


@mcp.tool()
async def fetch_pending_agent_mail() -> dict[str, Any]:
    """Drain results from the background remote-mail pump; never contacts the remote service."""
    async with _MAIL_PUMP_LOCK:
        queue = _load_mail_results()
        if not queue:
            return {"status": "ok", "submissions": [], "events": []}
        submissions = [item for batch in queue for item in batch.get("submissions", [])]
        events = [item for batch in queue for item in batch.get("events", [])]
        failed = any(batch.get("status") in {"error", "partial"} for batch in queue)
        _store_mail_results([])
        return {"status": "partial" if failed else "ok", "submissions": submissions, "events": events}




async def _run() -> None:
    controller = None if _remote_adapter() is not None else _controller()
    run_async = getattr(mcp, "run_async", None)
    if not callable(run_async):
        raise RuntimeError("FastMCP.run_async is required for this async server")
    pump_task = asyncio.create_task(_mail_pump_loop()) if _remote_adapter() is not None else None
    try:
        await run_async()
    finally:
        if pump_task is not None:
            pump_task.cancel()
            try:
                await pump_task
            except asyncio.CancelledError:
                pass
        if controller is not None:
            await controller.shutdown()


async def _mail_pump_loop() -> None:
    """Poll remote mail every configured interval while the MCP server is running."""
    interval = max(5, int(os.environ.get("TGIT_AGENT_MAIL_PUMP_INTERVAL", "30")))
    while True:
        try:
            await _pump_remote_agent_mail()
        except Exception:
            # _fetch_pending_agent_mail normally converts errors into queued results;
            # unexpected storage/runtime failures must not terminate future polling.
            pass
        await asyncio.sleep(interval)


def main() -> int:
    asyncio.run(_run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
