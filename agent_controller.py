"""Trusted single-project agent lifecycle coordinator.

This module wires together durable state, reflink snapshots, Bubblewrap command
construction, and the controller/worker socket. It deliberately accepts model
and patch-submission callbacks rather than embedding project-specific policy.
"""

from __future__ import annotations

import asyncio
import hashlib
import email
import fcntl
import importlib.metadata
import json
import logging
import mailbox
import os
import re
import secrets
import inspect
import subprocess
import sys
import time
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from agent_ipc import AgentControlServer, AgentIPCError
from agent_project import ProjectConfig, discover_project_root, load_project_config
from agent_sandbox import (
    SandboxCommand,
    SandboxPolicy,
    SandboxRuntimeLayout,
    RuntimeMount,
    build_runtime_layout,
    build_sandbox_command,
)
from agent_snapshot import (
    ProjectSnapshot,
    SnapshotError,
    create_project_snapshot,
    create_project_snapshot_from_mirror,
    remove_project_snapshot,
)
from agent_store import AgentStore, AgentStoreError, validate_agent_id

MAX_HISTORY_MESSAGES = 20_000
MAX_HISTORY_MESSAGE_BYTES = 8 * 1024 * 1024
MAX_MODEL_REQUEST_BYTES = 8 * 1024 * 1024
MAX_AGENT_MD_BYTES = 32 * 1024
_MAIL_ID_RE = re.compile(r"<[^<>\s]+>\Z")
_DESTINATION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
_COMMIT_RE = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")

_MODEL_ROLES = {"assistant", "system", "developer", "user"}


def _validate_model_messages(messages: Any, *, context: str, tool_protocol: bool = True) -> None:
    if not isinstance(messages, list):
        raise AgentControllerError(f"{context} must be a messages array")
    allowed = _MODEL_ROLES | ({"tool"} if tool_protocol else set())
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise AgentControllerError(f"{context}[{index}] must be a message object")
        role = message.get("role")
        if not isinstance(role, str) or role not in allowed:
            raise AgentControllerError(f"{context}[{index}] has unsupported role {role!r}; expected assistant, system, developer, user" + (", or tool for tool-call protocol" if tool_protocol else ""))


_ALLOWED_STATES = {
    "starting",
    "running",
    "halted",
    "awaiting_review",
    "review_received",
    "failed",
    "stopping",
    "stopped",
    "reaped",
}

ModelCallback = Callable[[dict[str, Any]], Any | Awaitable[Any]]
PatchSubmitCallback = Callable[[ProjectSnapshot, dict[str, Any]], Any | Awaitable[Any]]


def _configure_snapshot_git_identity(source_root: Path, snapshot_root: Path) -> None:
    """Copy only the controller project's effective commit identity locally."""
    identity: dict[str, str] = {}
    for key in ("user.name", "user.email"):
        try:
            result = subprocess.run(
                ["git", "-C", str(source_root), "config", "--get", key],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as err:
            raise AgentControllerError(f"Could not read Git {key} from controller project: {err}") from err
        if result.returncode != 0 or not result.stdout.strip():
            raise AgentControllerError(
                f"Git {key} is not configured for the controller project; configure it before starting agents"
            )
        identity[key] = result.stdout.rstrip("\n")

    for key, value in identity.items():
        try:
            result = subprocess.run(
                ["git", "-C", str(snapshot_root), "config", "--local", key, value],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as err:
            raise AgentControllerError(f"Could not set snapshot Git {key}: {err}") from err
        if result.returncode != 0:
            detail = result.stderr.strip() or f"git config failed with exit code {result.returncode}"
            raise AgentControllerError(f"Could not set snapshot Git {key}: {detail}")


logger = logging.getLogger(__name__)


class AgentControllerError(RuntimeError):
    """Raised for invalid controller requests or lifecycle operations."""


@dataclass
class _AgentRuntime:
    agent_id: str
    snapshot: ProjectSnapshot
    ipc: AgentControlServer
    process: asyncio.subprocess.Process
    monitor: asyncio.Task[None]
    lock: asyncio.Lock
    commands: asyncio.Queue[dict[str, Any]]
    model_calls: int = 0
    stop_requested: bool = False
    runtime_timer: asyncio.Task[None] | None = None
    runtime_started_at: float | None = None
    halt_notified: bool = False


class AgentController:
    """Manage workers for one Git project root."""

    def __init__(
        self,
        *,
        project_root: str | os.PathLike[str] | None,
        state_root: str | os.PathLike[str],
        snapshot_root: str | os.PathLike[str],
        model_callback: ModelCallback,
        patch_submit_callback: PatchSubmitCallback | None = None,
        sandbox_policy: SandboxPolicy = SandboxPolicy(),
        worker_command: tuple[str, ...] | None = None,
        runtime_layout: SandboxRuntimeLayout | None = None,
        runtime_version: str | None = None,
        runtime_app_path: str | os.PathLike[str] | None = None,
        bwrap: str = "bwrap",
        max_model_calls: int = 200,
        max_runtime_seconds: int = 43200,
        mail_lists: dict[str, dict[str, Any]] | None = None,
        main_agent_id: str | None = None,
        main_agent_destination: str | None = None,
    ) -> None:
        self.project_root = None if project_root is None else discover_project_root(project_root)
        self.project_config: ProjectConfig | None = (
            None if self.project_root is None else load_project_config(self.project_root)
        )
        self.store = AgentStore(state_root)
        from virtual_list import VirtualListLedger
        self.virtual_lists = VirtualListLedger(Path(state_root) / "virtual-list.sqlite3")
        state_path = self.store.state_root
        state_path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if state_path.is_symlink() or not state_path.is_dir() or state_path.stat().st_uid != os.getuid():
            raise AgentControllerError("Agent state root must be a real directory owned by the controller user")
        os.chmod(state_path, 0o700)
        self.log_root = state_path / "logs"
        self.log_root.mkdir(mode=0o700, exist_ok=True)
        if self.log_root.is_symlink() or not self.log_root.is_dir() or self.log_root.stat().st_uid != os.getuid():
            raise AgentControllerError("Agent log directory must be a real directory owned by the controller user")
        os.chmod(self.log_root, 0o700)
        self.snapshot_root = Path(snapshot_root).expanduser().absolute()
        if self.project_root is not None and (
            self.snapshot_root == self.project_root or self.snapshot_root.is_relative_to(self.project_root)
        ):
            raise AgentControllerError("Snapshot root must be outside the source project")
        self.snapshot_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.snapshot_root.is_symlink() or not self.snapshot_root.is_dir():
            raise AgentControllerError("Snapshot root must be a real directory")
        if self.snapshot_root.stat().st_uid != os.getuid():
            raise AgentControllerError("Snapshot root must be owned by the controller user")
        os.chmod(self.snapshot_root, 0o700)
        self.mail_lists = dict(mail_lists or {})
        self.main_agent_id = main_agent_id
        self.main_agent_destination = main_agent_destination
        self.list_inbox_path = Path(os.environ.get("TGIT_REVIEW_LIST_INBOX") or state_path / "tgit-review" / "list-inbox").expanduser()
        self.model_callback = model_callback
        self.patch_submit_callback = patch_submit_callback
        self.lifecycle_callback = None
        self.sandbox_policy = sandbox_policy
        self.worker_command = worker_command or (sys.executable, "-m", "agent_worker")
        self.runtime_version = runtime_version
        self.runtime_app_path = Path(runtime_app_path or sys.prefix).absolute()
        self.runtime_layout = runtime_layout or build_runtime_layout(
            runtime_dirs=(Path(sys.prefix),),
            runtime_files=tuple(
                Path(__file__).parent / name
                for name in (
                    "agent_worker.py", "agent_ipc.py", "agent_sandbox.py", "agent_snapshot.py",
                    "agent_project.py", "agent_store.py", "git_patch_selection.py", "test_subprocess.py",
                    "remote_agent_service.py", "remote_agent_config.py", "remote_agent_daemon.py",
                    "remote_agent_protocol.py", "remote_agent_upload.py", "llm.py", "mcp_test_runner.py",
                )
            ),
        )
        self.bwrap = bwrap
        self.max_model_calls = max(1, int(max_model_calls))
        self.max_runtime_seconds = max(1, int(max_runtime_seconds))
        self._runtimes: dict[str, _AgentRuntime] = {}
        # Dynamic project MCP tools are opt-in and controlled only by this controller.
        self._tool_allowlists: dict[str, set[str]] = {}
        self._tool_catalogs: dict[str, list[dict[str, Any]]] = {}
        self.default_tool_modules = ["mcp_test_runner"]
        self.default_tool_modules.extend(
            name.strip()
            for name in os.environ.get("TGIT_AGENT_DEFAULT_TOOLS", "").split(",")
            if name.strip() and name.strip() not in self.default_tool_modules
        )
        self._lock = asyncio.Lock()
        # Worker processes cannot survive a controller restart as managed workers.
        # Recover stale running bookkeeping without touching patch metadata/history.
        for entry in self.store.state_root.iterdir():
            if entry.name == "logs" or entry.is_symlink() or not entry.is_dir():
                continue
            try:
                metadata = self.store.get_metadata(entry.name)
                if metadata.get("state") == "running":
                    self.store.update_metadata(entry.name, {
                        "state": "stopped", "stop_reason": "controller_restarted", "worker_pid": None,
                    })
            except (AgentStoreError, OSError):
                continue

    @staticmethod
    def _validate_start_request(request: Any) -> tuple[list[dict[str, Any]], int, int]:
        if not isinstance(request, dict):
            raise AgentControllerError("start request must be an object")
        allowed = {"schema_version", "task", "history", "limits", "name", "model", "reasoning_effort", "personality"}
        unknown = set(request) - allowed
        if unknown:
            raise AgentControllerError(f"Unknown start request field(s): {', '.join(sorted(unknown))}")
        if type(request.get("schema_version")) is not int or request["schema_version"] != 1:
            raise AgentControllerError("schema_version must be 1")
        name = request.get("name")
        if name is not None and (
            not isinstance(name, str) or not name.strip() or len(name.strip()) > 100
            or any(ord(character) < 32 for character in name)
        ):
            raise AgentControllerError("name must be a non-empty string of at most 100 characters without controls")

        personality = request.get("personality", "default")
        if not isinstance(personality, str) or not personality.strip():
            raise AgentControllerError("personality must be a non-empty configured personality name")
        task = request.get("task")
        if task is not None and (not isinstance(task, str) or not task.strip()):
            raise AgentControllerError("task must be a non-empty string when provided")
        history = request.get("history", [])
        if not isinstance(history, list) or any(not isinstance(message, dict) for message in history):
            raise AgentControllerError("history must be an array of message objects")
        _validate_model_messages(history, context="history")
        if task is None and not history:
            raise AgentControllerError("Provide task, history, or both")
        if task is not None:
            history = [*history, {"role": "user", "content": task, "id": secrets.token_hex(16)}]
        if len(history) > MAX_HISTORY_MESSAGES:
            raise AgentControllerError("Initial history contains too many messages")
        if len(json.dumps(history, ensure_ascii=False).encode("utf-8")) > MAX_HISTORY_MESSAGE_BYTES:
            raise AgentControllerError("Initial history exceeds size limit")

        limits = request.get("limits", {})
        if not isinstance(limits, dict) or set(limits) - {"max_model_calls", "max_runtime_seconds"}:
            raise AgentControllerError("limits must contain only max_model_calls and max_runtime_seconds")
        calls = limits.get("max_model_calls", 200)
        runtime = limits.get("max_runtime_seconds", 43200)
        if type(calls) is not int or calls < 1 or type(runtime) is not int or runtime < 1:
            raise AgentControllerError("requested limits must be positive integers")
        model = request.get("model")
        if model is not None and (not isinstance(model, str) or not model.strip() or len(model) > 200):
            raise AgentControllerError("model must be a non-empty string of at most 200 characters")
        effort = request.get("reasoning_effort", "none")
        if not isinstance(effort, str) or effort not in {"none", "low", "medium", "high"}:
            raise AgentControllerError("reasoning_effort must be one of: none, low, medium, high")
        return history, calls, runtime

    async def start_agent(
        self,
        request: dict[str, Any],
        *,
        source_root: str | os.PathLike[str] | None = None,
        _mirror_path: str | os.PathLike[str] | None = None,
        _base_commit: str | None = None,
        _project_name: str | None = None,
        _sync_checkout: Path | None = None,
    ) -> dict[str, Any]:
        """Start an agent from the controller project or a trusted uploaded checkout.

        ``source_root`` is intended for the remote upload manager, which passes
        only its privately managed, finalized upload path. It is not an
        externally supplied worker path.
        """
        history, requested_calls, requested_runtime = self._validate_start_request(request)
        callback_owner = getattr(self.model_callback, "__self__", None)
        model = request.get("model", getattr(callback_owner, "model", None))
        reasoning_effort = request.get("reasoning_effort", getattr(callback_owner, "reasoning_effort", "none"))
        if source_root is None:
            if self.project_root is None:
                raise AgentControllerError("A project source is required for this controller")
            selected_project_root = self.project_root
        elif _mirror_path is not None and _base_commit is not None:
            # Remote uploads are overlays, not Git checkouts: the authoritative
            # Git repository is the managed bare mirror. Accept the managed
            # upload directory directly instead of requiring its .git entry.
            selected_project_root = Path(source_root).expanduser().resolve(strict=True)
            if not selected_project_root.is_dir():
                raise AgentControllerError("Uploaded project overlay must be a directory")
        else:
            selected_project_root = discover_project_root(source_root)
        selected_project_config = (
            self.project_config
            if selected_project_root == self.project_root
            else load_project_config(selected_project_root)
        )
        personalities = dict(getattr(self.project_config, "personalities", None) or {})
        personalities.update(getattr(selected_project_config, "personalities", None) or {})
        personality = request.get("personality", "default")
        if personality != "default" and personality not in personalities:
            raise AgentControllerError(f"Unknown personality {personality!r}; configure it in .agent-sandbox.toml [personalities]")
        prompt = personalities.get(personality)
        personality_guidance = dict(getattr(self.project_config, "personality_include_agent_md", None) or {})
        personality_guidance.update(getattr(selected_project_config, "personality_include_agent_md", None) or {})
        include_agent_md = personality_guidance.get(personality, True)
        agent_md = None
        if include_agent_md:
            guidance_path = selected_project_root / "AGENT.md"
            if guidance_path.is_symlink():
                raise AgentControllerError("Target project root AGENT.md must not be a symlink")
            try:
                if guidance_path.exists():
                    if not guidance_path.is_file() or guidance_path.stat().st_size > MAX_AGENT_MD_BYTES:
                        raise AgentControllerError("Target project root AGENT.md must be a regular file no larger than 32 KiB")
                    agent_md = guidance_path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as err:
                raise AgentControllerError(f"Could not read target project root AGENT.md: {err}") from err
        agent_id = secrets.token_hex(16)
        local_mirror: Path | None = None
        if self.project_root is not None and selected_project_root == self.project_root:
            mirrors_root = Path(self.store.state_root) / "project-mirrors"
            mirrors_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if mirrors_root.is_symlink() or not mirrors_root.is_dir():
                raise AgentControllerError("Managed project mirror root must not be a symlink")
            # Use the same readable project identifier as remote starts. The
            # remote convention replaces path separators with underscores;
            # using the resolved checkout path keeps distinct same-basename
            # checkouts distinct without opaque hashes.
            from remote_agent_adapter import _project_name
            project_name = _project_name(self.project_root.resolve())
            if not project_name or project_name in {".", ".."} or Path(project_name).name != project_name:
                raise AgentControllerError("Could not derive a safe managed project name")
            local_project_dir = mirrors_root / project_name
            if local_project_dir.exists() and not local_project_dir.is_dir():
                raise AgentControllerError("Managed project name collides with a non-directory")
            local_project_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if local_project_dir.is_symlink() or not local_project_dir.is_dir():
                raise AgentControllerError("Managed project mirror directory must not be a symlink")
            local_mirror = local_project_dir / "root"
            if local_mirror.is_symlink():
                raise AgentControllerError("Managed project mirror must not be a symlink")
            if not local_mirror.exists():
                subprocess.run(["git", "init", "--bare", str(local_mirror)], check=True, capture_output=True)
            if not local_mirror.is_dir():
                raise AgentControllerError("Managed project mirror is not a directory")
            subprocess.run(["git", "--git-dir", str(local_mirror), "fetch", str(self.project_root), "+refs/*:refs/*"], check=True, capture_output=True)
            base_result = subprocess.run(
                ["git", "-C", str(self.project_root), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            )
            local_base = base_result.stdout.strip()
            subprocess.run(
                ["git", "--git-dir", str(local_mirror), "fetch", str(self.project_root),
                 f"HEAD:refs/agent-sync/{local_base}"], check=True, capture_output=True,
            )
            try:
                from remote_agent_adapter import validate_submodule_layout
                modules = validate_submodule_layout(self.project_root, local_base)
            except Exception as err:
                raise AgentControllerError(f"Invalid local submodule layout: {err}") from err
            for _path, target, source_repo, pinned in modules:
                submirror = local_project_dir / target
                if submirror.is_symlink():
                    raise AgentControllerError(f"Managed submodule mirror must not be a symlink: {submirror}")
                if not submirror.exists():
                    subprocess.run(["git", "init", "--bare", str(submirror)], check=True, capture_output=True)
                source_gitdir = subprocess.run(
                    ["git", "-C", str(source_repo), "rev-parse", "--absolute-git-dir"],
                    check=True, capture_output=True, text=True,
                ).stdout.strip()
                subprocess.run(["git", "--git-dir", str(submirror), "fetch", source_gitdir, "+refs/*:refs/*"], check=True, capture_output=True)
                subprocess.run(["git", "--git-dir", str(submirror), "fetch", source_gitdir, f"{pinned}:refs/agent-sync/{pinned}"], check=True, capture_output=True)
        # MCP servers are installed entry points in the worker runtime, not project files.
        seeded = set(self.default_tool_modules)
        self._tool_allowlists[agent_id] = seeded
        destination = self.snapshot_root / agent_id
        mailbox_root = Path(self.store.state_root) / "mailboxes"
        mailbox_path = mailbox_root / agent_id
        state = "starting"
        snapshot: ProjectSnapshot | None = None
        ipc: AgentControlServer | None = None
        process: asyncio.subprocess.Process | None = None
        worker_log = None
        created = False
        mailbox_created = False
        try:
            mailbox_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if mailbox_root.is_symlink() or not mailbox_root.is_dir():
                raise AgentControllerError("Managed mailbox root must not be a symlink")
            os.chmod(mailbox_root, 0o700)
            mailbox_path.mkdir(mode=0o700)
            mailbox_created = True
            box = mailbox.Maildir(str(mailbox_path), create=True)
            box.close()
            for name in ("new", "cur", "tmp"):
                (mailbox_path / name).mkdir(mode=0o700)
            for child in mailbox_path.iterdir():
                if child.is_symlink() or not child.is_dir():
                    raise AgentControllerError("Managed mailbox contains an unexpected entry")
                os.chmod(child, 0o700)
            mirror = Path(_mirror_path).resolve(strict=True) if _mirror_path is not None else None
            if mirror is not None and _base_commit is not None:
                snapshot = create_project_snapshot_from_mirror(
                    mirror, selected_project_root, destination, _base_commit,
                )
            elif local_mirror is not None:
                snapshot = create_project_snapshot_from_mirror(
                    local_mirror, selected_project_root, destination, local_base,
                )
            else:
                snapshot = create_project_snapshot(selected_project_root, destination, trusted_mirror=mirror) if mirror else create_project_snapshot(selected_project_root, destination)
            if _sync_checkout is not None:
                subprocess.run(["rsync", "-a", "--checksum", "--delete", "--exclude", ".git", str(_sync_checkout) + "/", str(snapshot.project_root) + "/"], check=True)
            _configure_snapshot_git_identity(selected_project_root, snapshot.project_root)
            if _base_commit is not None:
                if _COMMIT_RE.fullmatch(_base_commit) is None:
                    raise AgentControllerError("Invalid mirror base commit")
                snapshot = ProjectSnapshot(snapshot.root, snapshot.project_root, _base_commit, snapshot.linked_worktree)
            socket_dir = Path(self.store.state_root) / "sockets"
            socket_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(socket_dir, 0o700)
            socket_path = socket_dir / f"{agent_id}.sock"

            metadata = {
                "schema_version": 1,
                "agent_id": agent_id,
                "name": request.get("name", "").strip() or f"Agent {agent_id[:8]}",
                "project_root": str(selected_project_root),
                "state": state,
                "created_at": time.time(),
                "updated_at": time.time(),
                "base_commit": snapshot.base_commit,
                **({"project_mirror": str(mirror), "project_name": _project_name} if mirror else {}),
                **({"project_mirror": str(local_mirror), "project_name": project_name} if local_mirror else {}),
                "runtime_version": self.runtime_version,
                "snapshot_root": str(snapshot.root),
                "snapshot_project": str(snapshot.project_root),
                "work_repository": str(snapshot.project_root),
                "linked_worktree": snapshot.linked_worktree,
                "worker_pid": None,
                "stop_reason": None,
                "model_calls": 0,
                "max_model_calls": min(requested_calls, self.max_model_calls),
                "max_runtime_seconds": min(requested_runtime, self.max_runtime_seconds),
                "runtime_used_seconds": 0.0,
                "socket_path": str(socket_path),
                "mailbox_path": str(mailbox_path),
                "worker_log": str(self.log_root / f"{agent_id}.log"),
                "parent_agent_id": None,
                "model": model,
                "reasoning_effort": reasoning_effort,
            }
            self.store.create(agent_id, metadata, history)
            created = True
            configured_subscriptions = selected_project_config.personality_subscriptions.get(personality, ())
            self.virtual_lists.apply_personality_config(agent_id, configured_subscriptions)

            handlers = {
                "worker.hello": self._handler(agent_id, self._hello),
                "history.append": self._handler(agent_id, self._append_history),
                "history.get": self._handler(agent_id, self._get_history),
                "model.complete": self._handler(agent_id, self._model_complete),
                "agent.update_state": self._handler(agent_id, self._update_state),
                "patch.submit": self._handler(agent_id, self._submit_patch),
                "agent.await_command": self._handler(agent_id, self._await_command),
                "agent.ask_operator": self._handler(agent_id, self._ask_operator),
                "agent.mail.read": self._handler(agent_id, self._mail_read),
                "agent.mail.ack": self._handler(agent_id, self._mail_ack),
                "agent.mail.send": self._handler(agent_id, self._mail_send),
                "agent.mail.send": self._handler(agent_id, self._mail_send),
                "agent.tools.get": self._handler(agent_id, self._get_tool_allowlist),
                "agent.tools.report": self._handler(agent_id, self._report_tool_catalog),
            }
            ipc = AgentControlServer(socket_path, handlers)
            await ipc.start()
            sandbox = build_sandbox_command(
                snapshot=snapshot,
                project_config=selected_project_config,
                policy=self.sandbox_policy,
                command=self.worker_command,
                bwrap=self.bwrap,
                controller_socket=socket_path,
                worker_env={
                    "AGENT_ID": agent_id,
                    "AGENT_BASE_COMMIT": snapshot.base_commit,
                    "PYTHONPATH": str(self.runtime_app_path),
                    **({"AGENT_SYSTEM_PROMPT": prompt} if prompt is not None else {}),
                    **({"AGENT_PROJECT_GUIDANCE": agent_md} if agent_md else {}),
                },
                runtime_layout=SandboxRuntimeLayout(
                    self.runtime_layout.mounts,
                    self.runtime_layout.symlinks,
                ),
                project_mirror=mirror or local_mirror,
            )
            log_path = self.log_root / f"{agent_id}.log"
            log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            worker_log = os.fdopen(log_fd, "wb", buffering=0)
            process = await asyncio.create_subprocess_exec(
                *sandbox.argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=worker_log,
                start_new_session=True,
            )
            worker_log.close()
            worker_log = None
            self.store.update_metadata(agent_id, {"worker_pid": process.pid, "state": "running"})
            runtime = _AgentRuntime(
                agent_id=agent_id,
                snapshot=snapshot,
                ipc=ipc,
                process=process,
                monitor=asyncio.create_task(asyncio.sleep(0)),
                lock=asyncio.Lock(),
                commands=asyncio.Queue(),
            )
            async with self._lock:
                self._runtimes[agent_id] = runtime
            runtime.monitor = asyncio.create_task(self._monitor_process(agent_id, process))
            remaining = max(0.0, float(metadata["max_runtime_seconds"]) - float(metadata.get("runtime_used_seconds", 0)))
            runtime.runtime_started_at = time.monotonic()
            runtime.runtime_timer = asyncio.create_task(
                self._enforce_runtime_limit(agent_id, remaining)
            )
            return {"status": "ok", "agent_id": agent_id, "state": "running", "base_commit": snapshot.base_commit}
        except Exception as err:
            if worker_log is not None:
                worker_log.close()
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            if ipc is not None:
                await ipc.stop()
            if snapshot is not None:
                try:
                    remove_project_snapshot(snapshot)
                except SnapshotError:
                    pass
            if mailbox_created:
                try:
                    self._remove_agent_mailbox(agent_id)
                except (OSError, AgentControllerError):
                    pass
            if created:
                self._tool_allowlists.pop(agent_id, None)
                self._tool_catalogs.pop(agent_id, None)
                try:
                    self.store.remove(agent_id)
                except AgentStoreError:
                    pass
            raise AgentControllerError(f"Could not start agent: {err}") from err

    def _agent_mailbox(self, agent_id: str) -> Path:
        root = Path(self.store.state_root) / "mailboxes"
        path = root / agent_id
        if root.is_symlink() or path.is_symlink() or not path.is_relative_to(root):
            raise AgentControllerError("Unsafe managed mailbox path")
        if not all((path / name).is_dir() and not (path / name).is_symlink() for name in ("new", "cur", "tmp")):
            raise AgentControllerError("Agent mailbox is missing or invalid")
        return path

    async def _mail_read(self, agent_id: str, params: dict[str, Any]) -> dict[str, Any]:
        if set(params) - {"limit", "offset"}:
            raise AgentControllerError("Mailbox read accepts only limit and offset")
        from mcp_mua import _scan
        messages, malformed = _scan(self._agent_mailbox(agent_id))
        limit = params.get("limit", 100); offset = params.get("offset", 0)
        if type(limit) is not int or not 1 <= limit <= 1000 or type(offset) is not int or offset < 0:
            raise AgentControllerError("Invalid mailbox pagination")
        return {"messages": messages[offset:offset + limit], "total": len(messages), "offset": offset, "limit": limit, "malformed": malformed}

    async def _mail_send(self, agent_id: str, params: dict[str, Any]) -> dict[str, Any]:
        """Send virtual mail to a controller-authorized list inbox, never fan out."""
        allowed = {"destination", "subject", "body", "to", "cc", "message_id"}
        if set(params) - allowed or not {"destination", "subject", "body"} <= set(params):
            raise AgentControllerError("Mail send requires destination, subject and body only with optional presentation headers")
        destination = params["destination"]
        if not isinstance(destination, str) or (not _DESTINATION_RE.fullmatch(destination) and destination != getattr(self, "main_agent_destination", None)):
            raise AgentControllerError("Invalid mail destination")
        lists = getattr(self, "mail_lists", {})
        configured = lists.get(destination) if isinstance(lists, dict) else None
        own = getattr(self, "main_agent_destination", None)
        own_agent = getattr(self, "main_agent_id", None) == agent_id and own == destination
        if configured is None and not own_agent:
            raise AgentControllerError("Destination is not authorized")
        allowed_agents = configured.get("agents", []) if isinstance(configured, dict) else []
        if not own_agent and agent_id not in allowed_agents:
            raise AgentControllerError("Destination is not authorized")
        subject, body = params["subject"], params["body"]
        if not isinstance(subject, str) or len(subject) > 998 or not isinstance(body, str) or len(body.encode("utf-8")) > 1024 * 1024:
            raise AgentControllerError("Invalid mail subject or body size")
        message_id = params.get("message_id")
        if message_id is None:
            message_id = f"<agent-{agent_id}-{hashlib.sha256((destination + subject + body).encode()).hexdigest()}@localhost>"
        if not isinstance(message_id, str) or not _MAIL_ID_RE.fullmatch(message_id):
            raise AgentControllerError("Invalid Message-ID")
        from email.message import EmailMessage
        message = EmailMessage()
        message["Message-ID"] = message_id
        message["From"] = f"agent-{agent_id}@localhost"
        message["To"] = str(params.get("to", destination))
        if "cc" in params:
            message["Cc"] = str(params["cc"])
        message["Subject"] = subject
        message.set_content(body)
        root = Path(getattr(self, "list_inbox_path", Path(os.environ.get("TGIT_REVIEW_LIST_INBOX") or Path(self.store.state_root) / "tgit-review" / "list-inbox")))
        path = self._agent_mailbox(agent_id) if own_agent else root
        if own_agent:
            if path.is_symlink() or not path.resolve().is_relative_to((Path(self.store.state_root) / "mailboxes").resolve()):
                raise AgentControllerError("Unsafe main-agent mailbox destination")
        elif path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise AgentControllerError("Unsafe list inbox destination")
        for name in ("new", "cur", "tmp"):
            (path / name).mkdir(mode=0o700, parents=True, exist_ok=True)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink():
            raise AgentControllerError("Unsafe list inbox root")
        lock_fd = os.open(root / ".mcp-mta.lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        box = mailbox.Maildir(str(path), create=True)
        try:
            if any(str(item.get("Message-ID", "")).strip() == message_id for item in box.itervalues()):
                return {"message_id": message_id, "destination": destination, "duplicate": True}
            box.add(message)
        finally:
            box.close()
            os.close(lock_fd)
        return {"message_id": message_id, "destination": destination, "duplicate": False}

    async def _mail_ack(self, agent_id: str, params: dict[str, Any]) -> dict[str, Any]:
        if set(params) != {"message_ids"} or not isinstance(params["message_ids"], list) or not params["message_ids"] or len(params["message_ids"]) > 1000:
            raise AgentControllerError("message_ids must be a non-empty list of at most 1000 IDs")
        from mcp_mua import _ack_path
        return _ack_path(self._agent_mailbox(agent_id), params["message_ids"])

    def deliver_agent_mail(self, agent_id: str, raw: bytes, message_id: str) -> None:
        """Insert one canonical list copy into a managed mailbox (host callers only)."""
        agent_id = validate_agent_id(agent_id)
        if not isinstance(raw, bytes) or len(raw) > 16 * 1024 * 1024:
            raise AgentControllerError("Invalid or oversized mail message")
        parsed = mailbox.MaildirMessage(raw)
        if parsed.get("Message-ID", "").strip() != message_id or not message_id:
            raise AgentControllerError("Canonical Message-ID mismatch")
        path = self._agent_mailbox(agent_id)
        box = mailbox.Maildir(str(path), create=False)
        try:
            for key, existing in box.iteritems():
                if existing.get("Message-ID", "").strip() == message_id:
                    return
            key = box.add(raw)
            box.flush()
            target = Path(box._lookup(key))
            with target.open("rb") as handle:
                os.fsync(handle.fileno())
        finally:
            box.close()

    def _remove_agent_mailbox(self, agent_id: str) -> None:
        state_root = getattr(self.store, "state_root", None)
        if state_root is None:
            return
        root = Path(state_root) / "mailboxes"
        path = root / agent_id
        if root.is_symlink() or path.is_symlink() or not path.is_relative_to(root):
            raise AgentControllerError("Unsafe mailbox cleanup path")
        if not path.exists():
            return
        if set(item.name for item in path.iterdir()) != {"new", "cur", "tmp"} or not all((path / name).is_dir() and not (path / name).is_symlink() for name in ("new", "cur", "tmp")):
            raise AgentControllerError("Refusing cleanup of unexpected mailbox path")
        shutil.rmtree(path)

    def _handler(self, agent_id: str, callback: Callable[..., Any]) -> Callable[[dict[str, Any]], Awaitable[Any]]:
        async def dispatch(params: dict[str, Any]) -> Any:
            runtime = self._runtimes.get(agent_id)
            if runtime is None:
                # Startup handshake and early messages can arrive before the
                # runtime map is populated; yield briefly for registration.
                for _ in range(100):
                    await asyncio.sleep(0.01)
                    runtime = self._runtimes.get(agent_id)
                    if runtime is not None:
                        break
            return await callback(agent_id, params)
        return dispatch

    async def _get_tool_allowlist(self, agent_id: str, _params: dict[str, Any]) -> dict[str, Any]:
        return {"tools": sorted(self._tool_allowlists.get(agent_id, set()))}

    async def _report_tool_catalog(self, agent_id: str, params: dict[str, Any]) -> dict[str, Any]:
        modules = params.get("modules")
        if not isinstance(modules, list) or len(modules) > 256:
            raise AgentControllerError("Invalid MCP catalog")
        encoded = json.dumps(modules, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > 512_000:
            raise AgentControllerError("MCP catalog exceeds size limit")
        valid = []
        for entry in modules:
            if not isinstance(entry, dict) or set(entry) != {"name", "items"} or not isinstance(entry["name"], str) or re.fullmatch(r"mcp_[A-Za-z0-9_-]+", entry["name"]) is None or not isinstance(entry["items"], list):
                raise AgentControllerError("Invalid MCP catalog entry")
            valid.append(entry)
        self._tool_catalogs[agent_id] = valid
        summary = [f"{entry['name']}[{', '.join(str(item.get('name', '?')) for item in entry['items'] if isinstance(item, dict)) or 'no tools'}]" for entry in valid]
        logger.info("Agent %s reported MCP catalog: %s", agent_id, "; ".join(summary) if summary else "empty catalog")
        return {"reported": len(valid)}

    async def get_agent_tools(self, agent_id: str) -> dict[str, Any]:
        agent_id = self.resolve_agent_id(agent_id)
        metadata = self.store.get_metadata(agent_id)
        enabled = self._tool_allowlists.get(agent_id, set())
        modules = [{**item, "enabled": item["name"] in enabled} for item in self._tool_catalogs.get(agent_id, [])]
        summary = [f"{item['name']}={'enabled' if item['enabled'] else 'disabled'}" for item in modules]
        logger.info("Agent %s MCP tool status: %s", agent_id, ", ".join(summary) if summary else "empty catalog (no discovered modules)")
        return {"agent_id": agent_id, "modules": modules}

    async def set_agent_tools(self, agent_id: str, tools: list[str]) -> dict[str, Any]:
        """Set opt-in MCP module names for a live agent (trusted operator API)."""
        agent_id = self.resolve_agent_id(agent_id)
        if not isinstance(tools, list) or any(not isinstance(name, str) or re.fullmatch(r"mcp_[A-Za-z0-9_-]+", name) is None for name in tools):
            raise AgentControllerError("tools must be MCP module names such as mcp_example")
        if len(set(tools)) != len(tools):
            raise AgentControllerError("tools must not contain duplicates")
        metadata = self.store.get_metadata(agent_id)
        if metadata.get("state") not in {"running", "halted", "awaiting_review", "review_received"}:
            raise AgentControllerError("Tools can only be changed for a live agent")
        runtime = self._runtimes.get(agent_id)
        if runtime is None or runtime.process.returncode is not None:
            raise AgentControllerError("Tools can only be changed for a live agent")
        available = {
            entry_point.name
            for entry_point in importlib.metadata.entry_points().select(group="tgit_agent.mcp_servers")
            if re.fullmatch(r"mcp_[A-Za-z0-9_-]+", entry_point.name)
        }
        if not set(tools) <= available:
            raise AgentControllerError("Requested MCP module is not installed in the agent runtime")
        self._tool_allowlists[agent_id] = set(tools)
        return {"agent_id": agent_id, "tools": sorted(tools)}

    async def _hello(self, agent_id: str, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("agent_id") != agent_id or params.get("protocol_version") != 1:
            raise AgentControllerError("Worker identity or protocol version mismatch")
        return {"protocol_version": 1, "agent_id": agent_id}

    async def _get_history(self, agent_id: str, _params: dict[str, Any]) -> dict[str, Any]:
        history = self.store.get_history(agent_id)
        _validate_model_messages(history, context="persisted history")
        return {"history": history}

    async def _append_history(self, agent_id: str, params: dict[str, Any]) -> dict[str, Any]:
        messages = params.get("messages")
        if not isinstance(messages, list) or len(messages) > MAX_HISTORY_MESSAGES:
            raise AgentControllerError("messages must be a bounded array")
        _validate_model_messages(messages, context="history append")
        encoded = json.dumps(messages, ensure_ascii=False).encode("utf-8")
        if len(encoded) > MAX_HISTORY_MESSAGE_BYTES:
            raise AgentControllerError("history append exceeds size limit")
        runtime = self._runtimes.get(agent_id)
        lock = runtime.lock if runtime is not None else asyncio.Lock()
        async with lock:
            history = self.store.append_history(agent_id, messages)
        return {"appended": len(messages), "message_count": len(history)}

    async def _model_complete(self, agent_id: str, params: dict[str, Any]) -> Any:
        _validate_model_messages(params.get("messages"), context="model.complete messages")
        if "tools" in params and not isinstance(params["tools"], list):
            raise AgentControllerError("tools must be an array")
        if len(json.dumps(params, ensure_ascii=False).encode("utf-8")) > MAX_MODEL_REQUEST_BYTES:
            raise AgentControllerError("model request exceeds size limit")
        runtime = self._runtimes.get(agent_id)
        if runtime is None:
            raise AgentControllerError("Agent runtime is unavailable")
        async with runtime.lock:
            metadata = self.store.get_metadata(agent_id)
            if runtime.model_calls >= metadata["max_model_calls"]:
                raise AgentControllerError("Agent model-call budget exhausted")
            runtime.model_calls += 1
            request_bytes = len(json.dumps(params, ensure_ascii=False).encode("utf-8"))
            self.store.update_metadata(
                agent_id,
                {
                    "model_calls": runtime.model_calls,
                    "last_model_request_at": time.time(),
                    "last_model_request_bytes": request_bytes,
                },
            )
        params = dict(params)
        if metadata.get("model") is not None:
            params["model"] = metadata["model"]
        if "reasoning_effort" in metadata:
            params["reasoning_effort"] = metadata["reasoning_effort"]
        result = self.model_callback(params)
        if inspect.isawaitable(result):
            result = await result
        if hasattr(result, "model_dump"):
            result = result.model_dump(mode="json")
        if not isinstance(result, dict):
            raise AgentControllerError("Model callback must return a JSON object")
        return result

    async def _update_state(self, agent_id: str, params: dict[str, Any]) -> dict[str, Any]:
        new_state = params.get("state")
        if new_state not in {"running", "halted", "awaiting_review", "review_received"}:
            raise AgentControllerError("Invalid worker-reported state")
        metadata = self.store.get_metadata(agent_id)
        if metadata.get("state") in {"stopped", "failed", "reaped"}:
            raise AgentControllerError(f"Cannot change terminal agent state {metadata.get('state')}")
        was_halted = metadata.get("state") == "halted"
        updated = self.store.update_metadata(agent_id, {"state": new_state, "stop_reason": params.get("stop_reason")})
        if new_state == "halted" and not was_halted:
            runtime = self._runtimes.get(agent_id)
            callback = self.lifecycle_callback
            if runtime is not None and not runtime.halt_notified and callable(callback):
                runtime.halt_notified = True
                result = callback(agent_id, updated)
                if inspect.isawaitable(result):
                    await result
        return {"state": updated["state"]}

    async def _submit_patch(self, agent_id: str, params: dict[str, Any]) -> Any:
        if self.patch_submit_callback is None:
            raise AgentControllerError("Patch submission is not configured")
        snapshot = self._runtimes[agent_id].snapshot
        base = params.get("base_commit")
        head = params.get("head_commit")
        if base != snapshot.base_commit or not isinstance(head, str) or _COMMIT_RE.fullmatch(head) is None:
            raise AgentControllerError("Patch request must identify the recorded base commit and a full commit hash")
        if head.lower() == base.lower():
            raise AgentControllerError(
                "There are no committed changes to submit. Make and commit the intended changes first; "
                "committing is expected and safe in the private agent repository and does not modify the operator checkout."
            )
        resolved = await asyncio.create_subprocess_exec(
            "git", "-C", str(snapshot.project_root), "rev-parse", "--verify", "--end-of-options", f"{head}^{{commit}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        resolved_out, resolved_err = await resolved.communicate()
        if resolved.returncode != 0 or resolved_out.decode().strip().lower() != head.lower():
            raise AgentControllerError(f"Patch head does not resolve to a commit in the snapshot: {resolved_err.decode(errors='replace')}")
        check = await asyncio.create_subprocess_exec(
            "git", "-C", str(snapshot.project_root), "merge-base", "--is-ancestor", base, head,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _stdout, stderr = await check.communicate()
        if check.returncode != 0:
            raise AgentControllerError(f"Patch head is not based on the recorded base commit: {stderr.decode(errors='replace')}")
        result = self.patch_submit_callback(snapshot, {**params, "agent_id": agent_id})
        if inspect.isawaitable(result):
            result = await result
        self.store.update_metadata(agent_id, {"state": "awaiting_review", "submitted_head": head})
        return result

    async def _ask_operator(self, agent_id: str, params: dict[str, Any]) -> dict[str, Any]:
        message = params.get("message")
        if not isinstance(message, str) or not message.strip() or len(message) > 20_000:
            raise AgentControllerError("message must be a non-empty string of at most 20000 characters")
        self.store.update_metadata(agent_id, {
            "state": "awaiting_operator", "stop_reason": "awaiting_operator", "operator_question": message,
            "operator_response": None,
        })
        runtime = self._runtimes[agent_id]
        while True:
            command = await runtime.commands.get()
            if command.get("command") == "shutdown":
                raise AgentControllerError("Worker is shutting down")
            messages = command.get("messages", [])
            response = "\n".join(str(m.get("content", "")) for m in messages if isinstance(m, dict))
            self.store.update_metadata(agent_id, {"operator_response": response, "operator_question": None, "state": "running", "stop_reason": None})
            return {"response": response}

    async def _await_command(self, agent_id: str, params: dict[str, Any]) -> dict[str, Any]:
        timeout = params.get("timeout_seconds", 3600)
        if type(timeout) not in {int, float} or timeout < 0 or timeout > 86400:
            raise AgentControllerError("timeout_seconds must be between 0 and 86400")
        runtime = self._runtimes[agent_id]
        try:
            return await asyncio.wait_for(runtime.commands.get(), timeout=float(timeout))
        except asyncio.TimeoutError:
            return {"command": "timeout"}

    async def _monitor_process(self, agent_id: str, process: asyncio.subprocess.Process) -> None:
        await process.wait()
        runtime = self._runtimes.get(agent_id)
        if runtime is None:
            return
        metadata = self.store.get_metadata(agent_id)
        self._charge_runtime(agent_id, runtime)
        if runtime.runtime_timer is not None:
            runtime.runtime_timer.cancel()
        if metadata.get("state") not in {"stopped", "failed", "reaped", "halted"}:
            final_state = "stopped" if runtime.stop_requested else ("failed" if process.returncode else "halted")
            metadata = self.store.update_metadata(
                agent_id,
                {
                    "state": final_state,
                    "stop_reason": "operator_stopped" if runtime.stop_requested else metadata.get("stop_reason"),
                    "exit_code": process.returncode,
                },
            )
            callback = self.lifecycle_callback
            if not runtime.stop_requested and final_state == "halted" and callable(callback):
                result = callback(agent_id, metadata)
                if inspect.isawaitable(result):
                    await result
        await runtime.ipc.stop()

    def _charge_runtime(self, agent_id: str, runtime: _AgentRuntime) -> None:
        """Persist active worker time exactly once at a lifecycle boundary."""
        started = getattr(runtime, "runtime_started_at", None)
        if started is None:
            return
        elapsed = max(0.0, time.monotonic() - started)
        runtime.runtime_started_at = None
        metadata = self.store.get_metadata(agent_id)
        self.store.update_metadata(agent_id, {
            "runtime_used_seconds": float(metadata.get("runtime_used_seconds", 0)) + elapsed,
        })

    async def _enforce_runtime_limit(self, agent_id: str, seconds: float) -> None:
        await asyncio.sleep(seconds)
        runtime = self._runtimes.get(agent_id)
        if runtime is not None and runtime.process.returncode is None:
            runtime.stop_requested = True
            self.store.update_metadata(agent_id, {"state": "stopping", "stop_reason": "runtime_limit"})
            runtime.process.terminate()
            try:
                await asyncio.wait_for(runtime.process.wait(), timeout=3)
            except asyncio.TimeoutError:
                runtime.process.kill()
                await runtime.process.wait()

    async def list_agents(self) -> list[dict[str, Any]]:
        """Return metadata for every safely readable agent record."""
        agents = []
        for entry in self.store.state_root.iterdir():
            if entry.name == "logs" or entry.is_symlink() or not entry.is_dir():
                continue
            try:
                metadata = self.store.get_metadata(entry.name)
                metadata["history_summary"] = self.store.get_cached_summary(entry.name)
                agents.append(metadata)
            except (AgentStoreError, OSError):
                continue
        agents.sort(key=lambda metadata: (metadata.get("created_at", 0), metadata.get("agent_id", "")))
        return agents

    def resolve_agent_id(self, agent_id: str) -> str:
        """Resolve a full ID or a unique hexadecimal prefix against stored agents."""
        validate_agent_id(agent_id)
        try:
            self.store.get_metadata(agent_id)
            return agent_id
        except AgentStoreError:
            pass
        if not re.fullmatch(r"[0-9a-fA-F]+", agent_id):
            raise AgentControllerError(f"Unknown agent ID or invalid hexadecimal prefix: {agent_id}")
        matches = []
        for entry in self.store.state_root.iterdir():
            if entry.name == "logs" or entry.is_symlink() or not entry.is_dir():
                continue
            if entry.name.lower().startswith(agent_id.lower()):
                try:
                    self.store.get_metadata(entry.name)
                    matches.append(entry.name)
                except AgentStoreError:
                    continue
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise AgentControllerError(f"Unknown agent ID prefix: {agent_id}")
        raise AgentControllerError(f"Ambiguous agent ID prefix: {agent_id}")

    async def get_status(self, agent_id: str) -> dict[str, Any]:
        return self.store.get_metadata(self.resolve_agent_id(agent_id))

    async def list_agents_requiring_attention(self) -> list[dict[str, Any]]:
        """List agents awaiting operator input or carrying submitted patches."""
        result = []
        for metadata in await self.list_agents():
            state = metadata.get("state")
            submitted = bool(metadata.get("submitted_head"))
            patch_decision_matches = (
                (metadata.get("patch_applied_acknowledgement") or {}).get("submitted_head")
                == metadata.get("submitted_head")
                or (metadata.get("patch_rejection") or {}).get("submitted_head")
                == metadata.get("submitted_head")
            )
            if (submitted and not patch_decision_matches) or state in {"awaiting_review", "halted"} or metadata.get("stop_reason") == "awaiting_command":
                reasons = (["submitted_patch"] if submitted and not patch_decision_matches else [])
                if state in {"awaiting_review", "halted"}: reasons.append(state)
                if metadata.get("stop_reason") == "awaiting_command": reasons.append("awaiting_command")
                result.append({**metadata, "requires_attention": True, "attention_reasons": reasons})
        return result

    async def acknowledge_submitted_patch_applied(self, agent_id: str) -> dict[str, Any]:
        """Record an operator's explicit acknowledgement that submitted work is applied.

        This preserves submitted_head and review artifacts; it only unlocks reaping.
        Repeated acknowledgements for the same head are idempotent.
        """
        metadata = self.store.get_metadata(agent_id)
        head = metadata.get("submitted_head")
        if not head:
            if metadata.get("patch_applied_acknowledgement"):
                return metadata
            raise AgentControllerError("Agent has no submitted patch to acknowledge")
        runtime = self._runtimes.get(agent_id)
        if runtime is not None and runtime.process.returncode is None:
            raise AgentControllerError("Stop the agent before acknowledging its submitted patch")
        if metadata.get("state") not in {"awaiting_review", "stopped", "halted", "failed"}:
            raise AgentControllerError("Agent must be inactive before acknowledging its submitted patch")
        acknowledgement = metadata.get("patch_applied_acknowledgement")
        if acknowledgement and acknowledgement.get("submitted_head") == head:
            return metadata
        from datetime import datetime, timezone
        acknowledgement = {"submitted_head": head, "acknowledged_at": datetime.now(timezone.utc).isoformat()}
        return self.store.update_metadata(agent_id, {"patch_applied_acknowledgement": acknowledgement})

    async def reject_submitted_patch(self, agent_id: str, reason: str | None = None) -> dict[str, Any]:
        """Record an operator rejection without treating it as application."""
        if reason is not None and (not isinstance(reason, str) or len(reason) > 4000):
            raise AgentControllerError("reason must be a string of at most 4000 characters")
        metadata = self.store.get_metadata(agent_id)
        head = metadata.get("submitted_head")
        if not head:
            if metadata.get("patch_rejection"):
                return metadata
            raise AgentControllerError("Agent has no submitted patch to reject")
        runtime = self._runtimes.get(agent_id)
        if runtime is not None and runtime.process.returncode is None:
            raise AgentControllerError("Stop the agent before rejecting its submitted patch")
        if metadata.get("state") not in {"awaiting_review", "stopped", "halted", "failed"}:
            raise AgentControllerError("Agent must be inactive before rejecting its submitted patch")
        rejection = metadata.get("patch_rejection")
        if rejection and rejection.get("submitted_head") == head:
            return metadata
        from datetime import datetime, timezone
        rejection = {"submitted_head": head, "rejected_at": datetime.now(timezone.utc).isoformat()}
        if reason is not None:
            rejection["reason"] = reason
        return self.store.update_metadata(agent_id, {"patch_rejection": rejection})

    async def cleanup_agents(self, retention_days: int, *, dry_run: bool = True, include_unresolved_questions: bool = False, include_unacknowledged_submissions: bool = False, now: float | None = None) -> dict[str, Any]:
        """Report or reap eligible agents older than a retention window."""
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 0:
            raise AgentControllerError("retention_days must be a non-negative integer")
        if not isinstance(dry_run, bool):
            raise AgentControllerError("dry_run must be a boolean")
        cutoff = (time.time() if now is None else now) - retention_days * 86400
        agents = await self.list_agents()
        eligible: list[str] = []
        results = []
        for metadata in agents:
            agent_id = metadata.get("agent_id")
            created_at = metadata.get("created_at")
            if not isinstance(agent_id, str) or isinstance(created_at, bool) or not isinstance(created_at, (int, float)):
                continue
            if created_at > cutoff:
                continue
            state = metadata.get("state")
            submitted_head = metadata.get("submitted_head")
            acknowledged = submitted_head and ((metadata.get("patch_applied_acknowledgement") or {}).get("submitted_head") == submitted_head or (metadata.get("patch_rejection") or {}).get("submitted_head") == submitted_head)
            if state not in {"stopped", "failed", "halted", "awaiting_review", "review_received"}:
                results.append({"agent_id": agent_id, "status": "excluded", "reason": "state_not_stopped_or_failed", "state": state})
            elif (metadata.get("operator_question") or state == "halted" or metadata.get("stop_reason") == "awaiting_command") and not include_unresolved_questions:
                results.append({"agent_id": agent_id, "status": "excluded", "reason": "unresolved_operator_question"})
            elif ((submitted_head and not acknowledged) or state in {"awaiting_review", "review_received"}) and not include_unacknowledged_submissions:
                results.append({"agent_id": agent_id, "status": "excluded", "reason": "submitted_patch_requires_operator_review", "submitted_head": submitted_head})
            else:
                eligible.append(agent_id)
                results.append({"agent_id": agent_id, "status": "eligible" if dry_run else "pending"})
        if not dry_run and eligible:
            reaped = await self.reap_agents(eligible, include_unresolved_questions=include_unresolved_questions, include_unacknowledged_submissions=include_unacknowledged_submissions)
            by_id = {item.get("agent_id"): item for item in reaped["results"]}
            results = [by_id.get(item.get("agent_id"), item) if item.get("status") == "pending" else item for item in results]
        return {"retention_days": retention_days, "cutoff": cutoff, "dry_run": dry_run, "results": results}

    async def reap_agents(self, agent_ids: list[str], *, include_unresolved_questions: bool = False, include_unacknowledged_submissions: bool = False) -> dict[str, Any]:
        """Safely bulk-reap stopped/failed agents with explicit data-loss opt-ins."""
        agent_ids = [self.resolve_agent_id(item) for item in agent_ids] if isinstance(agent_ids, list) else agent_ids
        if not isinstance(agent_ids, list) or not agent_ids or any(not isinstance(item, str) for item in agent_ids):
            raise AgentControllerError("agent_ids must be a non-empty list of agent IDs")
        results = []
        seen: set[str] = set()
        for agent_id in agent_ids:
            if agent_id in seen:
                results.append({"agent_id": agent_id, "status": "excluded", "reason": "duplicate_id"})
                continue
            seen.add(agent_id)
            try:
                metadata = self.store.get_metadata(agent_id)
                submitted_head = metadata.get("submitted_head")
                patch_decision_matches = submitted_head and (
                    (metadata.get("patch_applied_acknowledgement") or {}).get("submitted_head") == submitted_head
                    or (metadata.get("patch_rejection") or {}).get("submitted_head") == submitted_head
                )
                unresolved = metadata.get("state") == "halted" or metadata.get("stop_reason") == "awaiting_command" or bool(metadata.get("operator_question"))
                submission = (submitted_head and not patch_decision_matches) or metadata.get("state") in {"awaiting_review", "review_received"}
                if unresolved and not include_unresolved_questions:
                    results.append({"agent_id": agent_id, "status": "excluded", "reason": "unresolved_operator_question"})
                elif submission and not include_unacknowledged_submissions:
                    results.append({"agent_id": agent_id, "status": "excluded", "reason": "submitted_patch_requires_operator_review", "submitted_head": submitted_head})
                elif metadata.get("state") not in {"stopped", "failed"}:
                    results.append({"agent_id": agent_id, "status": "excluded", "reason": "state_not_stopped_or_failed", "state": metadata.get("state")})
                else:
                    reaped = await self._reap_agent(agent_id)
                    if unresolved or submission:
                        reaped["warning"] = "Forced cleanup may lose agent history, unanswered questions, or submitted-work context; review artifacts and shared mirrors are retained."
                    results.append({**reaped, "status": "reaped"})
            except (AgentStoreError, AgentControllerError, OSError) as err:
                results.append({"agent_id": agent_id, "status": "excluded", "reason": str(err)})
        return {"results": results}

    async def stop_agents(self, agent_ids: list[str] | None = None) -> dict[str, Any]:
        """Stop eligible workers in bulk; submitted-patch workers are preserved for review."""
        if isinstance(agent_ids, list):
            agent_ids = [self.resolve_agent_id(item) for item in agent_ids]
        selected = agent_ids if agent_ids is not None else [a["agent_id"] for a in await self.list_agents()]
        if not isinstance(selected, list) or any(not isinstance(i, str) for i in selected):
            raise AgentControllerError("agent_ids must be a list of agent IDs")
        results = []
        for agent_id in dict.fromkeys(selected):
            try:
                metadata = self.store.get_metadata(agent_id)
                runtime = self._runtimes.get(agent_id)
                # Submitted patches remain protected from reaping/restarting, but
                # stopping their worker is required before review acknowledgement.
                if runtime is None and metadata.get("state") not in {"awaiting_review"}:
                    results.append({"agent_id": agent_id, "status": "excluded", "reason": "no_active_worker", "state": metadata.get("state")})
                else:
                    stopped = await self.stop_agent(agent_id)
                    results.append({**stopped, "agent_id": agent_id, "status": "stopped"})
            except Exception as err:
                results.append({"agent_id": agent_id, "status": "error", "reason": str(err)})
        return {"results": results}

    async def restart_agents(self, agent_ids: list[str]) -> dict[str, Any]:
        """Recover eligible stopped agents as new children, retaining original history/snapshot."""
        agent_ids = [self.resolve_agent_id(item) for item in agent_ids] if isinstance(agent_ids, list) else agent_ids
        if not isinstance(agent_ids, list) or not agent_ids or any(not isinstance(i, str) for i in agent_ids):
            raise AgentControllerError("agent_ids must be a non-empty list of agent IDs")
        results = []
        for agent_id in dict.fromkeys(agent_ids):
            try:
                metadata = self.store.get_metadata(agent_id)
                if metadata.get("state") != "stopped" or metadata.get("submitted_head"):
                    results.append({"agent_id": agent_id, "status": "excluded", "reason": "not_restartable", "state": metadata.get("state")})
                    continue
                result = await self.continue_agent(agent_id, [{"role": "user", "content": "Resume the previous task from the saved history."}])
                results.append({**result, "status": "restarted"})
            except Exception as err:
                results.append({"agent_id": agent_id, "status": "error", "reason": str(err)})
        return {"results": results}

    async def get_agent_log(self, agent_id: str, *, max_bytes: int = 64 * 1024) -> dict[str, Any]:
        """Return the bounded tail of a worker's captured stderr log."""
        agent_id = self.resolve_agent_id(agent_id)
        if type(max_bytes) is not int or not 1 <= max_bytes <= 1024 * 1024:
            raise AgentControllerError("max_bytes must be between 1 and 1048576")
        self.store.get_metadata(agent_id)
        log_path = self.log_root / f"{agent_id}.log"
        if log_path.is_symlink() or not log_path.is_file():
            return {"agent_id": agent_id, "log": "", "truncated": False}
        with log_path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            truncated = size > max_bytes
            stream.seek(max(0, size - max_bytes))
            content = stream.read(max_bytes).decode("utf-8", errors="replace")
        return {"agent_id": agent_id, "log": content, "truncated": truncated}

    async def get_history(self, agent_id: str) -> list[dict[str, Any]]:
        return self.store.get_history(self.resolve_agent_id(agent_id))

    async def continue_agent(self, agent_id: str, messages: list[dict[str, Any]], *, model: str | None = None, reasoning_effort: str | None = None, sync_checkout: Path | None = None) -> dict[str, Any]:
        agent_id = self.resolve_agent_id(agent_id)
        validate = self.store.get_metadata(agent_id)
        if model is not None and (not isinstance(model, str) or not model.strip() or len(model) > 200):
            raise AgentControllerError("model must be a non-empty string of at most 200 characters")
        if reasoning_effort is not None and (not isinstance(reasoning_effort, str) or reasoning_effort not in {"none", "low", "medium", "high"}):
            raise AgentControllerError("reasoning_effort must be one of: none, low, medium, high")
        if validate.get("state") not in {"halted", "stopped", "awaiting_operator", "awaiting_review", "review_received"}:
            raise AgentControllerError(f"Agent cannot continue from state {validate.get('state')}")
        if not messages or any(not isinstance(message, dict) for message in messages):
            raise AgentControllerError("continue requires one or more message objects")
        _validate_model_messages(messages, context="continue messages")
        runtime = self._runtimes.get(agent_id)
        if (validate.get("stop_reason") in {"awaiting_review", "awaiting_operator"} and runtime is not None
                and runtime.process.returncode is None):
            if validate.get("stop_reason") == "awaiting_operator":
                self.store.update_metadata(agent_id, {"state": "running", "stop_reason": "operator_response_queued"})
                await runtime.commands.put({"command": "operator_response", "messages": messages})
                return {"agent_id": agent_id, "state": "running", "queued_messages": len(messages)}
            self.store.append_history(agent_id, messages)
            await runtime.commands.put({"command": "review_feedback", "messages": messages})
            return {"agent_id": agent_id, "state": "review_received", "queued_messages": len(messages)}
        if runtime is None or runtime.process.returncode is not None:
            # Stopped is an operator-requested termination (or controller shutdown),
            # while halted is a worker's natural completion. Both are recoverable
            # only when no patch has already been submitted.
            if validate.get("state") not in {"halted", "stopped", "awaiting_operator"}:
                raise AgentControllerError("Only inactive halted or stopped agents can be restarted")
            if validate.get("submitted_head"):
                raise AgentControllerError("An agent with a submitted patch cannot be restarted")
            restarting = getattr(self, "_restarting_agents", None)
            if restarting is None:
                restarting = self._restarting_agents = set()
            snapshot_project = Path(validate.get("snapshot_project", ""))
            snapshot_root = Path(validate.get("snapshot_root", ""))
            if (not snapshot_project.is_absolute() or not snapshot_root.is_relative_to(self.snapshot_root)
                    or snapshot_project.is_symlink() or not snapshot_project.is_dir()
                    or snapshot_project.parent != snapshot_root):
                raise AgentControllerError("Recorded agent snapshot is unavailable or invalid")
            history = self.store.get_history(agent_id)
            if agent_id in restarting:
                raise AgentControllerError("Agent restart is already in progress")
            pending_question = validate.get("operator_question")
            if pending_question is not None:
                # A question is answered only by the distinct operator continuation;
                # reconcile its saved assistant call into a tool result.
                response = validate.get("operator_response")
                if response is None:
                    response = "\n".join(str(m.get("content", "")) for m in messages if isinstance(m, dict))
                    # Record the submitted answer before changing history. A retry
                    # after a crash must reuse this exact answer, not replace it.
                    self.store.update_metadata(agent_id, {"operator_response": response})
                pending_ids: list[str] = []
                completed_ids = {m.get("tool_call_id") for m in history if m.get("role") == "tool"}
                for item in history:
                    if item.get("role") != "assistant":
                        continue
                    for call in item.get("tool_calls", []):
                        fn = call.get("function", {}) if isinstance(call, dict) else {}
                        if fn.get("name") == "ask_operator" and call.get("id") not in completed_ids:
                            pending_ids.append(call["id"])
                if pending_ids:
                    tool_results = [{"role": "tool", "tool_call_id": call_id, "content": json.dumps({"response": response}, ensure_ascii=False)} for call_id in pending_ids]
                    history = self.store.append_history(agent_id, tool_results)
                    self.store.update_metadata(agent_id, {"operator_question": None, "operator_response": response})
                    messages = []
                else:
                    # If history already contains the answer, a retry must not
                    # create another user turn (nor deliver a second answer).
                    messages = []
            if len(history) + len(messages) > MAX_HISTORY_MESSAGES or len(json.dumps([*history, *messages], ensure_ascii=False).encode("utf-8")) > MAX_HISTORY_MESSAGE_BYTES:
                raise AgentControllerError("Continued history exceeds size limit")
            restarting.add(agent_id)
            try:
                start_options = {"source_root": snapshot_project}
                if validate.get("project_mirror"):
                    start_options.update(_mirror_path=validate["project_mirror"], _base_commit=validate["base_commit"], _project_name=validate.get("project_name"))
                if sync_checkout is not None:
                    start_options["_sync_checkout"] = sync_checkout
                restarted = await self.start_agent(
                    {"schema_version": 1, "history": [*history, *messages], "name": validate.get("name", "Agent"),
                     "limits": {"max_runtime_seconds": max(1, int(float(validate.get("max_runtime_seconds", getattr(self, "max_runtime_seconds", 43200))) - float(validate.get("runtime_used_seconds", 0))))},
                     "model": model if model is not None else validate.get("model"),
                     "reasoning_effort": reasoning_effort if reasoning_effort is not None else validate.get("reasoning_effort", "none")},
                    **start_options,
                )
            finally:
                restarting.discard(agent_id)
            self.store.update_metadata(restarted["agent_id"], {"parent_agent_id": agent_id})
            return {**restarted, "parent_agent_id": agent_id, "queued_messages": len(messages)}
        if sync_checkout is not None:
            raise AgentControllerError("Cannot sync a live agent")
        if model is not None or reasoning_effort is not None:
            self.store.update_metadata(agent_id, {
                **({"model": model} if model is not None else {}),
                **({"reasoning_effort": reasoning_effort} if reasoning_effort is not None else {}),
            })
        self.store.append_history(agent_id, messages)
        command = {"command": "review_feedback", "messages": messages}
        await runtime.commands.put(command)
        self.store.update_metadata(agent_id, {"state": "review_received"})
        return {"agent_id": agent_id, "state": "review_received", "queued_messages": len(messages)}

    async def stop_agent(self, agent_id: str) -> dict[str, Any]:
        agent_id = self.resolve_agent_id(agent_id)
        runtime = self._runtimes.get(agent_id)
        if runtime is None:
            metadata = self.store.get_metadata(agent_id)
            if metadata.get("state") == "awaiting_review":
                # No runtime means there is no worker to receive a stop command.
                # Restrict this transition to the inactive review-waiting state.
                self.store.update_metadata(agent_id, {"state": "stopped", "stop_reason": "operator_stopped"})
                return self.store.get_metadata(agent_id)
            return {"agent_id": agent_id, "state": metadata.get("state"), "message": "No live worker process."}
        # Publish stopping before teardown, but do not let an IPC/monitor failure
        # strand durable state there after the child has exited. Process exit is
        # authoritative; submitted-head metadata is deliberately untouched.
        runtime.stop_requested = True
        self._charge_runtime(agent_id, runtime)
        timer = getattr(runtime, "runtime_timer", None)
        if timer is not None:
            timer.cancel()
        self.store.update_metadata(agent_id, {"state": "stopping"})
        failure: BaseException | None = None
        try:
            await runtime.ipc.close_worker()
        except BaseException as err:
            failure = err
        try:
            if runtime.process.returncode is None:
                runtime.process.terminate()
                try:
                    await asyncio.wait_for(runtime.process.wait(), timeout=3)
                except asyncio.TimeoutError:
                    runtime.process.kill()
                    await runtime.process.wait()
            if runtime.process.returncode is not None:
                try:
                    await runtime.monitor
                except BaseException as err:
                    if failure is None:
                        failure = err
                # The monitor normally commits this transition. Reconcile it here
                # as well so a monitor race/failure cannot leave `stopping` behind.
                latest = self.store.get_metadata(agent_id)
                if latest.get("state") == "stopping":
                    self.store.update_metadata(agent_id, {
                        "state": "stopped", "stop_reason": latest.get("stop_reason", "operator_stopped"),
                        "exit_code": runtime.process.returncode,
                    })
        except BaseException:
            # Never claim inactivity until process.wait()/returncode confirms exit.
            raise
        if failure is not None:
            raise failure
        return self.store.get_metadata(agent_id)

    async def shutdown(self) -> None:
        """Stop all live workers before the controller process exits."""
        agent_ids = list(self._runtimes)
        if agent_ids:
            await asyncio.gather(*(self.stop_agent(agent_id) for agent_id in agent_ids), return_exceptions=True)

    async def _reap_agent(self, agent_id: str) -> dict[str, Any]:
        metadata = self.store.get_metadata(agent_id)
        runtime = self._runtimes.get(agent_id)
        if runtime is not None and runtime.process.returncode is None:
            raise AgentControllerError("Worker process is still running")
        if metadata.get("state") not in {"stopped", "failed", "halted", "reaped"}:
            raise AgentControllerError("Stop the agent before reaping it")
        submitted_head = metadata.get("submitted_head")
        rejected = metadata.get("patch_rejection", {}).get("submitted_head") == submitted_head
        acknowledged = metadata.get("patch_applied_acknowledgement", {}).get("submitted_head") == submitted_head
        if submitted_head and not (rejected or acknowledged):
            raise AgentControllerError("Agent has a submitted patch; preserve its snapshot and review artifacts, reject it, or acknowledge it as already applied")
        snapshot_path = Path(metadata["snapshot_root"])
        if not snapshot_path.is_relative_to(self.snapshot_root):
            raise AgentControllerError("Recorded snapshot path is outside managed snapshot root")
        remove_project_snapshot(snapshot_path)
        ledger = getattr(self, "virtual_lists", None)
        if ledger is not None:
            ledger.revoke_recipient(agent_id)
        self._remove_agent_mailbox(agent_id)
        if runtime is not None:
            self._runtimes.pop(agent_id, None)
        self.store.remove(agent_id)
        return {"agent_id": agent_id, "state": "reaped"}

