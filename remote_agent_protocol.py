"""Versioned, allowlisted JSON protocol for the fixed remote SSH endpoint."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from dataclasses import dataclass
from typing import Mapping

from remote_agent_config import RemoteAgentConfig


SCHEMA_VERSION = 1
MAX_REQUEST_BYTES = 1_048_576
MAX_RESPONSE_BYTES = 4_194_304
# Retained for callers that import the original fixed endpoint constant.
REMOTE_COMMAND = "python3 -m remote_agent_service --stdio-v1"
_ID_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
_OPERATIONS = frozenset({"prepare_upload", "finalize_upload", "start", "submit_patch", "status", "history", "continue", "stop", "stop_agents", "restart_agents", "logs", "reap", "reap_agents", "cleanup_agents", "acknowledge_patch_applied", "nack_patch", "list_agents", "set_tools", "agent_tools", "summarize_history", "fetch_pending_agent_mail", "acknowledge_event_mail", "acknowledge_mail_item", "integrate_submission", "ensure_project", "ensure_module", "get_submission", "get_project_repository", "update_virtual_list_config"})


class RemoteProtocolError(ValueError):
    """Raised for invalid protocol messages or failed remote responses."""


def _validate_id(value: object, name: str) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 128
        or value[0] not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        or any(character not in _ID_CHARACTERS for character in value)
    ):
        raise RemoteProtocolError(f"Invalid {name}")
    return value


def _bounded_int(value: object, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise RemoteProtocolError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def validate_request(value: object) -> dict[str, object]:
    """Validate a request envelope without accepting shell commands or paths."""
    if not isinstance(value, dict):
        raise RemoteProtocolError("Remote request must be a JSON object")
    operation = value.get("operation")
    if not isinstance(operation, str) or operation not in _OPERATIONS:
        raise RemoteProtocolError("Unknown remote operation")

    common = {"schema_version", "operation", "request_id"}
    expected: dict[str, set[str]] = {
        "prepare_upload": common | {"upload_id"},
        "finalize_upload": common | {"upload_id"},
        "ensure_project": common | {"project_name", "source_path"},
        "ensure_module": common | {"project_name", "module_target"},
        "start": common | {"upload_id", "request"},
        "status": common | {"agent_id"},
        "history": common | {"agent_id", "limit"},
        "continue": common | {"agent_id", "messages"},
        "stop": common | {"agent_id"},
        "stop_agents": common,
        "restart_agents": common | {"agent_ids"},
        "reap_agents": common | {"agent_ids"},
        "cleanup_agents": common | {"retention_days", "dry_run", "include_unresolved_questions", "include_unacknowledged_submissions"},
        "logs": common | {"agent_id", "max_bytes"},
        "reap": common | {"agent_id"},
        "acknowledge_patch_applied": common | {"agent_id"},
        "nack_patch": common | {"agent_id", "reason"},
        "list_agents": common,
        "fetch_pending_agent_mail": common,
        "acknowledge_event_mail": common | {"event_id", "message_id"},
        "acknowledge_mail_item": common | {"item_id"},
        "integrate_submission": common | {"agent_id", "version", "approved"},
        "set_tools": common | {"agent_id", "tools"},
        "agent_tools": common | {"agent_id"},
        "summarize_history": common | {"agent_id"},
        "get_submission": common | {"agent_id", "version"},
        "get_project_repository": common | {"source_path"},
        "update_virtual_list_config": common | {"config", "digest"},
        "submit_patch": common | {"agent_id", "base_commit", "head_commit", "version", "cover_letter_message", "derived_from"},
    }
    if operation == "continue" and "upload_id" in value:
        expected["continue"] = expected["continue"] | {"upload_id"}
    actual_fields = set(value)
    if operation == "submit_patch":
        expected[operation] = expected[operation] - {"version"}
        if actual_fields not in (expected[operation] - {"derived_from"}, (expected[operation] - {"derived_from"}) | {"version"}, expected[operation], expected[operation] | {"version"}):
            raise RemoteProtocolError(f"Invalid fields for remote operation {operation!r}")
    elif actual_fields != expected[operation]:
        raise RemoteProtocolError(f"Invalid fields for remote operation {operation!r}")
    if operation == "update_virtual_list_config":
        from virtual_list_config import canonical_config, config_digest
        config = value.get("config")
        digest = value.get("digest")
        if not isinstance(config, dict) or len(json.dumps(config, separators=(",", ":")).encode()) > 1_048_576:
            raise RemoteProtocolError("Invalid or oversized virtual-list config")
        try:
            canonical_config(config)
        except Exception as err:
            raise RemoteProtocolError("Invalid virtual-list config") from err
        if not isinstance(digest, str) or config_digest(config) != digest:
            raise RemoteProtocolError("Virtual-list config digest mismatch")
    if value.get("schema_version") != SCHEMA_VERSION:
        raise RemoteProtocolError("Unsupported remote protocol schema version")
    _validate_id(value.get("request_id"), "request_id")
    if operation in {"prepare_upload", "finalize_upload", "start"}:
        _validate_id(value.get("upload_id"), "upload_id")
        if operation == "start" and not isinstance(value.get("request"), dict):
            raise RemoteProtocolError("start request payload must be an object")
    elif operation == "ensure_module":
        project_name = value.get("project_name")
        module_target = value.get("module_target")
        if not isinstance(project_name, str) or not 1 <= len(project_name) <= 4096:
            raise RemoteProtocolError("Invalid project name")
        if (
            not isinstance(module_target, str)
            or len(module_target) > 128
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", module_target) is None
            or module_target in {".", ".."}
        ):
            raise RemoteProtocolError("Invalid module target")
    elif operation == "ensure_project":
        if any(not isinstance(value.get(k), str) or not 1 <= len(value[k]) <= 4096 for k in ("project_name", "source_path")):
            raise RemoteProtocolError("Invalid project identity")
    elif operation == "get_project_repository":
        if not isinstance(value.get("source_path"), str) or not value["source_path"].startswith("/") or len(value["source_path"]) > 4096:
            raise RemoteProtocolError("Invalid project source path")
    elif operation == "get_submission":
        _validate_id(value.get("agent_id"), "agent_id")
        _bounded_int(value.get("version"), "version", 1, 2**31 - 1)
    elif operation == "integrate_submission":
        _validate_id(value.get("agent_id"), "agent_id")
        _bounded_int(value.get("version"), "version", 1, 2**31 - 1)
        if value.get("approved") is not True:
            raise RemoteProtocolError("Integration requires explicit approval")
    elif operation == "acknowledge_mail_item":
        _validate_id(value.get("item_id"), "item_id")
    elif operation == "acknowledge_event_mail":
        _validate_id(value.get("event_id"), "event_id")
        if not isinstance(value.get("message_id"), str) or len(value["message_id"]) > 998:
            raise RemoteProtocolError("message_id must be bounded text")
    elif operation == "submit_patch":
        _validate_id(value.get("agent_id"), "agent_id")
        _bounded_int(value.get("version", 1), "version", 1, 2**31 - 1)
        _bounded_int(value.get("version"), "version", 1, 2**31 - 1)
        for field, maximum in (("base_commit", 128), ("head_commit", 128), ("cover_letter_message", 65536)): 
            item = value.get(field)
            if not isinstance(item, str) or not item or len(item) > maximum:
                raise RemoteProtocolError(f"{field} must be bounded non-empty text")
        sources = value.get("derived_from", [])
        if not isinstance(sources, list) or any(not isinstance(source, dict) or set(source) != {"agent_id", "submitted_head"} or any(not isinstance(source[k], str) or not source[k].strip() for k in ("agent_id", "submitted_head")) for source in sources):
            raise RemoteProtocolError("derived_from must be a list of agent_id/submitted_head provenance entries")
        if not isinstance(value.get("repo_path"), str) or len(value["repo_path"]) > 4096:
            raise RemoteProtocolError("repo_path must be bounded text")
        if not isinstance(value.get("unacknowledged_only"), bool):
            raise RemoteProtocolError("unacknowledged_only must be boolean")
    elif operation not in {"list_agents", "stop_agents", "cleanup_agents", "fetch_pending_agent_mail", "acknowledge_event_mail", "acknowledge_mail_item", "integrate_submission", "get_submission"}:
        _validate_id(value.get("agent_id"), "agent_id")
        if operation == "nack_patch" and (value["reason"] is not None and (not isinstance(value["reason"], str) or len(value["reason"]) > 4000)):
            raise RemoteProtocolError("reason must be null or a string of at most 4000 characters")
        if operation == "set_tools":
            tools = value.get("tools")
            if (
                not isinstance(tools, list)
                or len(tools) > 256
                or any(not isinstance(name, str) or re.fullmatch(r"mcp_[A-Za-z0-9_-]+", name) is None for name in tools)
                or len(set(tools)) != len(tools)
            ):
                raise RemoteProtocolError("tools must be unique MCP module names")
        elif operation == "history":
            _bounded_int(value.get("limit"), "limit", 1, 10_000)
        elif operation == "logs":
            _bounded_int(value.get("max_bytes"), "max_bytes", 1, 1_048_576)
        elif operation == "continue":
            if "upload_id" in value:
                _validate_id(value["upload_id"], "upload_id")
            messages = value.get("messages")
            if (
                not isinstance(messages, list)
                or not messages
                or len(messages) > 1000
                or any(not isinstance(message, dict) for message in messages)
                or len(json.dumps(messages, ensure_ascii=False).encode("utf-8")) > 100_000
            ):
                raise RemoteProtocolError("continue messages must be a non-empty bounded array of objects")
    if operation == "cleanup_agents":
        _bounded_int(value.get("retention_days"), "retention_days", 0, 36500)
        if not isinstance(value.get("dry_run"), bool):
            raise RemoteProtocolError("dry_run must be a boolean")
        if any(not isinstance(value.get(flag), bool) for flag in ("include_unresolved_questions", "include_unacknowledged_submissions")):
            raise RemoteProtocolError("cleanup opt-ins must be booleans")
    if operation in {"reap_agents", "restart_agents"}:
        ids = value.get("agent_ids")
        if not isinstance(ids, list) or not ids or len(ids) > 500 or any(not isinstance(i, str) for i in ids):
            raise RemoteProtocolError("agent_ids must be a non-empty bounded array")
        for agent_id in ids:
            _validate_id(agent_id, "agent_id")
    return value


def dispatch_request(
    message: object,
    handlers: Mapping[str, object],
) -> dict[str, object]:
    """Validate then dispatch one operation through a daemon-owned handler map."""
    request = validate_request(message)
    operation = request["operation"]
    handler = handlers.get(operation)
    if not callable(handler):
        raise RemoteProtocolError(f"Remote operation is unavailable: {operation}")
    result = handler(request)
    try:
        # Verify handler output is JSON-safe before it reaches the wire.
        json.dumps(result, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as err:
        raise RemoteProtocolError("Remote operation returned a non-JSON result") from err
    return {
        "schema_version": SCHEMA_VERSION,
        "request_id": request["request_id"],
        "ok": True,
        "result": result,
        "error": None,
    }


def error_response(request_id: str | None, error: Exception) -> dict[str, object]:
    """Build a bounded error envelope without exposing exception details."""
    safe_request_id = request_id if isinstance(request_id, str) and _is_valid_id(request_id) else None
    message = str(error)[:500] if isinstance(error, RemoteProtocolError) else "Remote operation failed"
    return {
        "schema_version": SCHEMA_VERSION,
        "request_id": safe_request_id,
        "ok": False,
        "result": None,
        "error": {"code": "request_failed", "message": message},
    }


def _is_valid_id(value: str) -> bool:
    return (
        1 <= len(value) <= 128
        and value[0] in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        and all(character in _ID_CHARACTERS for character in value)
    )


@dataclass(frozen=True)
class RemoteAgentClient:
    """Send validated JSON requests over one fixed SSH command."""

    config: RemoteAgentConfig
    timeout_seconds: float = 30.0

    def request(self, message: Mapping[str, object]) -> dict[str, object]:
        validated = validate_request(dict(message))
        try:
            encoded = json.dumps(validated, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as err:
            raise RemoteProtocolError(f"Request is not JSON serializable: {err}") from err
        if len(encoded) > MAX_REQUEST_BYTES:
            raise RemoteProtocolError("Remote request exceeds the size limit")

        try:
            app_dir = self.config.remote_base_dir / "app"
            python = app_dir / ".venv" / "bin" / "python"
            remote_command = (
                f"cd {shlex.quote(str(app_dir))} && "
                f"{shlex.quote(str(python))} -m remote_agent_service --base-dir "
                f"{shlex.quote(str(self.config.remote_base_dir))} --stdio-v1"
            )
            completed = subprocess.run(
                ("ssh", self.config.ssh_host, remote_command),
                input=encoded + bytes((10,)),
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as err:
            raise RemoteProtocolError(f"Remote SSH request failed: {err}") from err
        if completed.returncode != 0:
            detail = completed.stderr.decode("utf-8", errors="replace").strip()
            if detail:
                detail = detail[-1000:]
                raise RemoteProtocolError(
                    f"Remote endpoint exited with status {completed.returncode}: {detail}"
                )
            raise RemoteProtocolError(f"Remote endpoint exited with status {completed.returncode}")
        if len(completed.stdout) > MAX_RESPONSE_BYTES:
            raise RemoteProtocolError("Remote response exceeds the size limit")
        try:
            response = json.loads(completed.stdout)
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            raise RemoteProtocolError("Remote endpoint returned invalid JSON") from err
        if not isinstance(response, dict) or set(response) != {
            "schema_version", "request_id", "ok", "result", "error"
        }:
            raise RemoteProtocolError("Remote endpoint returned an invalid response envelope")
        if response["schema_version"] != SCHEMA_VERSION:
            raise RemoteProtocolError("Remote endpoint protocol version mismatch")
        if not isinstance(response["ok"], bool):
            raise RemoteProtocolError("Remote response has an invalid ok field")
        if response["ok"] and response["error"] is not None:
            raise RemoteProtocolError("Successful remote response unexpectedly has an error")
        if not response["ok"] and not isinstance(response["error"], dict):
            raise RemoteProtocolError("Failed remote response has no structured error")
        if not response["ok"] and response["request_id"] is None:
            error = response["error"]
            detail = error.get("message", "Remote endpoint rejected the request")
            raise RemoteProtocolError(str(detail)[:500])
        if response["request_id"] != validated["request_id"]:
            raise RemoteProtocolError(
                "Remote response request_id does not match "
                f"(expected {validated['request_id']!r}, got {response['request_id']!r})"
            )
        return response
