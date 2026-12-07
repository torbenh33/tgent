"""Thin local adapter for uploading a project and starting a remote agent."""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
import uuid
import warnings
import configparser
import re
from pathlib import Path, PurePosixPath

from remote_agent_config import RemoteAgentConfig
from remote_agent_protocol import RemoteAgentClient, RemoteProtocolError, validate_request


class RemoteAgentAdapterError(RuntimeError):
    """Raised when project upload or remote agent startup fails."""


def _project_name(project: Path) -> str:
    return str(project).replace(os.sep, "_")


def _read_submodules(project: Path, base: str) -> list[tuple[str, str, Path, str]]:
    """Validate recursive submodules and their commits in colocated siblings."""
    result: list[tuple[str, str, Path, str]] = []
    visited: set[tuple[Path, str]] = set()
    targets: set[str] = set()

    def walk(repo: Path, commit: str, prefix: str, depth: int) -> None:
        if depth > 8:
            raise RemoteAgentAdapterError("Submodule nesting exceeds maximum depth")
        identity = (repo.resolve(), commit)
        if identity in visited:
            raise RemoteAgentAdapterError("Submodule cycle detected")
        visited.add(identity)
        config = repo / ".gitmodules"
        entries: dict[str, str] = {}
        if config.exists():
            parser = configparser.RawConfigParser()
            try:
                parser.read(config, encoding="utf-8")
            except (OSError, configparser.Error) as err:
                raise RemoteAgentAdapterError(f"Invalid .gitmodules: {err}") from err
            if len(parser.sections()) > 32:
                raise RemoteAgentAdapterError("Too many submodules")
            for section in parser.sections():
                if not section.startswith('submodule "') or not parser.has_option(section, "path") or not parser.has_option(section, "url"):
                    raise RemoteAgentAdapterError("Unsupported .gitmodules entry")
                path, url = parser.get(section, "path"), parser.get(section, "url")
                if (not path or path.startswith("/") or "\\" in path or "\x00" in path
                        or any(part in {"", ".", ".."} for part in path.split("/"))):
                    raise RemoteAgentAdapterError(f"Unsafe submodule path: {path}")
                if not re.fullmatch(r"\.\./[A-Za-z0-9._-]+", url):
                    raise RemoteAgentAdapterError(f"Submodule URL must be exactly a safe sibling path: {url}")
                target = url[3:]
                if target in {".", ".."}:
                    raise RemoteAgentAdapterError(f"Unsafe submodule mirror target: {target}")
                if target in targets:
                    raise RemoteAgentAdapterError(f"Submodule mirror target collision: {target}")
                targets.add(target)
                entries[path] = target
        tree = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "-z", commit], capture_output=True, check=True).stdout
        links = [item for item in tree.split(b"\0") if item.startswith(b"160000 commit ")]
        if len(links) > 32:
            raise RemoteAgentAdapterError("Too many submodules")
        for item in links:
            meta, raw_path = item.split(b"\t", 1)
            sha, path = meta.decode().split()[2], raw_path.decode()
            if path not in entries:
                raise RemoteAgentAdapterError(f"Index contains an unmapped submodule gitlink: {prefix}{path}")
            checkout = repo / path
            if checkout.is_symlink() or not checkout.is_dir():
                raise RemoteAgentAdapterError(f"Submodule checkout missing or symlinked: {prefix}{path}")
            source = checkout.resolve(strict=True)
            try:
                pinned = subprocess.run(["git", "-C", str(source), "rev-parse", "--verify", f"{sha}^{{commit}}"], capture_output=True, text=True, check=True).stdout.strip()
            except (OSError, subprocess.CalledProcessError) as err:
                raise RemoteAgentAdapterError(f"Submodule checkout or pinned commit unavailable: {prefix}{path}@{sha}") from err
            if pinned != sha:
                raise RemoteAgentAdapterError(f"Pinned submodule commit mismatch: {prefix}{path}@{sha}")
            dirty = subprocess.run(["git", "-C", str(source), "status", "--porcelain", "--untracked-files=all"], capture_output=True, text=True, check=True).stdout
            if dirty:
                raise RemoteAgentAdapterError(f"Submodule {prefix}{path} is dirty or has untracked files")
            result.append((prefix + path, entries[path], source, sha))
            walk(source, sha, prefix + path + "/", depth + 1)

    walk(project, base, "", 0)
    # A superproject gitlink can only be fetched once its target repository has
    # been populated. Return deepest dependencies first.
    return list(reversed(result))


def validate_submodule_layout(project_root: str | Path, base: str) -> list[tuple[str, str, Path, str]]:
    """Authoritatively validate pinned recursive gitlinks and sibling mirror targets."""
    return _read_submodules(Path(project_root).resolve(strict=True), base)


class RemoteAgentAdapter:
    """Synchronize Git objects and working-tree files for remote agents."""

    def __init__(self, config: RemoteAgentConfig, *, client=None, rsync: str = "rsync") -> None:
        self.config = config
        self.client = client or RemoteAgentClient(config)
        self.rsync = rsync

    def _sync_project(self, project_root, *, base=None, expected_name=None, upload_id=None, upload_files=True):
        project = Path(project_root).expanduser().resolve(strict=True)
        git = ["git", "-C", str(project)]
        try:
            if base is None:
                base = subprocess.run([*git, "rev-parse", "--verify", "HEAD^{commit}"], capture_output=True, text=True, check=True).stdout.strip()
            if not isinstance(base, str) or len(base) not in (40, 64) or any(c not in "0123456789abcdef" for c in base):
                raise RemoteAgentAdapterError("Invalid recorded base commit")
            tree = subprocess.run([*git, "ls-tree", "-r", "-z", base], capture_output=True, check=True).stdout
            index = subprocess.run([*git, "ls-files", "--stage", "-z"], capture_output=True, check=True).stdout
            modules = _read_submodules(project, base)
            # Continuation is based on the recorded snapshot, but refs and staged
            # gitlinks may have advanced locally. Publish those dependencies too.
            if upload_files is False and modules:
                head = subprocess.run([*git, "rev-parse", "--verify", "HEAD^{commit}"], capture_output=True, text=True, check=True).stdout.strip()
                known = {(path, target, str(source), pinned) for path, target, source, pinned in modules}
                for entry in _read_submodules(project, head):
                    identity = (entry[0], entry[1], str(entry[2]), entry[3])
                    if identity not in known:
                        modules.append(entry)
                        known.add(identity)
                modules.sort(key=lambda item: item[0].count("/"), reverse=True)
            if any(entry.startswith(b"160000 ") for entry in index.split(b"\0") if entry) and not modules:
                raise RemoteAgentAdapterError("Index contains an unmapped submodule gitlink")
            name = _project_name(project)
            if expected_name is not None and name != expected_name:
                raise RemoteAgentAdapterError("Continuation project does not match the agent project")
            ensured = self._request("ensure_project", project_name=name, source_path=str(project))
            if ensured.get("collision"):
                warnings.warn(f"Project mirror name collision: {name}", RuntimeWarning)
            remote = str(self.config.project_root_dir / name / "root")
            destination = f"{self.config.ssh_host}:{shlex.quote(remote)}"
            for path, target, source, pinned in modules:
                self._request("ensure_module", project_name=name, module_target=target)
                module_remote = str(self.config.project_root_dir / name / target)
                subprocess.run(["git", "-C", str(source), "push", f"{self.config.ssh_host}:{shlex.quote(module_remote)}", "+refs/*:refs/*", f"{pinned}:refs/agent-sync/{pinned}"], check=True, capture_output=True)
            subprocess.run([*git, "push", destination, "+refs/*:refs/*", f"{base}:refs/agent-sync/{base}"], check=True, capture_output=True)
            if not upload_files:
                return name, base, None
            selected_upload = upload_id or uuid.uuid4().hex
            self._request("prepare_upload", upload_id=selected_upload)
            remote_path = str(self.config.uploads_dir / "incoming" / selected_upload)
            subprocess.run([self.rsync, "-a", "--checksum", "--delete", "--exclude", ".git", "--", str(project) + "/", f"{self.config.ssh_host}:{shlex.quote(remote_path)}/"], check=True)
            self._request("finalize_upload", upload_id=selected_upload)
            return name, base, selected_upload
        except (OSError, subprocess.CalledProcessError) as err:
            raise RemoteAgentAdapterError(f"Project synchronization failed: {err}") from err

    def start(self, project_root, request, *, request_id=None, upload_id=None):
        name, base, selected_upload = self._sync_project(project_root, upload_id=upload_id)
        message = validate_request({"schema_version": 1, "operation": "start", "request_id": request_id or uuid.uuid4().hex,
                                    "upload_id": selected_upload, "request": {**request, "_project_name": name, "_base_commit": base}})
        try:
            result = self.client.request(message)
        except RemoteProtocolError as err:
            raise RemoteAgentAdapterError(f"Remote start request failed: {err}") from err
        if not result["ok"]:
            raise RemoteAgentAdapterError("Remote service rejected agent start")
        return result

    def list_agents(self) -> list[dict[str, object]]:
        """List all agents registered by the remote controller."""
        return self._request("list_agents").get("agents", [])

    def status(self, agent_id: str) -> dict[str, object]:
        """Retrieve persisted remote agent status."""
        return self._request("status", agent_id=agent_id)

    def history(self, agent_id: str, *, limit: int = 10_000) -> dict[str, object]:
        """Retrieve the most recent bounded remote conversation messages."""
        return self._request("history", agent_id=agent_id, limit=limit)

    def summarize_history(self, agent_id: str) -> str:
        """Summarize a remote conversation using the remote service LLM."""
        result = self._request("summarize_history", agent_id=agent_id)
        summary = result.get("summary")
        if not isinstance(summary, str): raise RemoteAgentAdapterError("Remote history summary is invalid")
        return summary


    def continue_agent(self, agent_id: str, messages: list[dict[str, object]], project_root: str | os.PathLike[str] | None = None) -> dict[str, object]:
        """Continue using the recorded base, optionally transferring current files."""
        if project_root is None:
            return self._request("continue", agent_id=agent_id, messages=messages)
        status = self._request("status", agent_id=agent_id)
        if status.get("state") in {"awaiting_review", "review_received"}:
            return self._request("continue", agent_id=agent_id, messages=messages)
        base, name = status.get("base_commit"), status.get("project_name")
        if not isinstance(base, str) or not isinstance(name, str):
            raise RemoteAgentAdapterError("Agent has no recorded mirror or base commit")
        self._sync_project(project_root, base=base, expected_name=name, upload_files=False)
        return self._request("continue", agent_id=agent_id, messages=messages)

    def get_agent_tools(self, agent_id: str) -> dict[str, object]:
        """Retrieve discovered remote project MCP tools and enabled status."""
        return self._request("agent_tools", agent_id=agent_id)

    def set_agent_tools(self, agent_id: str, tools: list[str]) -> dict[str, object]:
        """Set the remote controller's explicit MCP tool allowlist."""
        return self._request("set_tools", agent_id=agent_id, tools=tools)

    def stop(self, agent_id: str) -> dict[str, object]:
        """Stop a remote agent and wait for its worker to exit."""
        return self._request("stop", agent_id=agent_id)

    def logs(self, agent_id: str, *, max_bytes: int = 65_536) -> dict[str, object]:
        """Retrieve a bounded tail of the remote worker stderr log."""
        return self._request("logs", agent_id=agent_id, max_bytes=max_bytes)

    def get_project_repository(self, source_path: str) -> str:
        """Look up the registered reference repository for the specified local project."""
        result = self._request("get_project_repository", source_path=source_path)
        repository = result.get("repository_url")
        if not isinstance(repository, str) or not repository:
            raise RemoteAgentAdapterError("Remote project repository response is invalid")
        return repository

    def list_submissions(self, agent_id: str) -> list[int]:
        """List available immutable versions for a registered remote agent."""
        # The service intentionally exposes point lookups only; probe consecutive
        # versions until the first absent version, preserving sparse local semantics.
        versions = []
        for version in range(1, 10000):
            try:
                self.get_submission(agent_id, version)
            except Exception:
                break
            versions.append(version)
        return versions

    def get_submission(self, agent_id: str, version: int) -> dict[str, object]:
        """Retrieve durable submission metadata for operator integration."""
        result = self._request("get_submission", agent_id=agent_id, version=version)
        if not isinstance(result, dict):
            raise RemoteAgentAdapterError("Invalid submission metadata")
        return result

    def integrate_submission(self, agent_id: str, version: int, *, approved: bool = False) -> dict[str, object]:
        """Explicitly integrate one approved version into its isolated remote worktree."""
        return self._request("integrate_submission", agent_id=agent_id, version=version, approved=approved)

    def acknowledge_patch_applied(self, agent_id: str) -> dict[str, object]:
        """Record explicit acknowledgement of an already-applied submitted patch."""
        return self._request("acknowledge_patch_applied", agent_id=agent_id)

    def reap(self, agent_id: str) -> dict[str, object]:
        """Reap one eligible remote agent."""
        return self._request("reap", agent_id=agent_id)

    def reap_agents(self, agent_ids: list[str]) -> dict[str, object]:
        """Bulk reap through one remote protocol request."""
        return self._request("reap_agents", agent_ids=agent_ids)

    def cleanup_agents(self, retention_days: int, *, dry_run: bool = True, include_unresolved_questions: bool = False, include_unacknowledged_submissions: bool = False) -> dict[str, object]:
        """Run retention cleanup on remote service-owned state and snapshots."""
        return self._request("cleanup_agents", retention_days=retention_days, dry_run=dry_run, include_unresolved_questions=include_unresolved_questions, include_unacknowledged_submissions=include_unacknowledged_submissions)

    def stop_agents(self) -> dict[str, object]:
        """Stop eligible remote workers in one request."""
        return self._request("stop_agents")

    def restart_agents(self, agent_ids: list[str]) -> dict[str, object]:
        """Bulk restart eligible agents through one request."""
        return self._request("restart_agents", agent_ids=agent_ids)

    def nack_patch(self, agent_id: str, reason: str | None = None) -> dict[str, object]:
        """Record operator rejection of an inactive submitted patch."""
        return self._request("nack_patch", agent_id=agent_id, reason=reason)

    def fetch_pending_agent_mail(self) -> dict[str, list[dict[str, object]]]:
        """Fetch serialized submission and lifecycle email for local import."""
        result = self._request("fetch_pending_agent_mail")
        if not isinstance(result.get("submissions"), list) or not isinstance(result.get("events"), list):
            raise RemoteAgentAdapterError("Remote pending agent mail response is invalid")
        return {"submissions": result["submissions"], "events": result["events"], "items": result.get("items", [])}

    def update_virtual_list_config(self, config: dict[str, object], digest: str) -> dict[str, object]:
        """Apply an authoritative list snapshot remotely and return confirmation."""
        return self._request("update_virtual_list_config", config=config, digest=digest)

    def acknowledge_mail_item(self, item_id: str) -> dict[str, object]:
        """Mark a remote inbox item fetched after durable local import."""
        return self._request("acknowledge_mail_item", item_id=item_id)

    def acknowledge_event_mail(self, event_id: str, message_id: str) -> dict[str, object]:
        """Mark lifecycle mail materialized after successful local Maildir import."""
        return self._request("acknowledge_event_mail", event_id=event_id, message_id=message_id)

    def _request(self, operation: str, **fields: object) -> dict[str, object]:
        message = {
            "schema_version": 1,
            "operation": operation,
            "request_id": uuid.uuid4().hex,
            **fields,
        }
        try:
            response = self.client.request(message)
        except RemoteProtocolError as err:
            raise RemoteAgentAdapterError(f"Remote {operation} request failed: {err}") from err
        if not response["ok"]:
            error = response.get("error")
            detail = error.get("message", "Remote operation failed") if isinstance(error, dict) else "Remote operation failed"
            raise RemoteAgentAdapterError(str(detail))
        result = response.get("result")
        if not isinstance(result, dict):
            raise RemoteAgentAdapterError(f"Remote {operation} returned a non-object result")
        return result
