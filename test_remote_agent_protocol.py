"""Tests for the fixed SSH remote-agent request protocol."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import jsonschema

import pytest

from remote_agent_config import RemoteAgentConfig
from remote_agent_protocol import (
    MAX_REQUEST_BYTES,
    REMOTE_COMMAND,
    RemoteAgentClient,
    RemoteProtocolError,
    validate_request,
)


def test_checked_in_schemas_are_parseable_and_validate_current_fixtures() -> None:
    schema_dir = Path(__file__).parent / "schemas"
    schemas = [json.loads(path.read_text()) for path in sorted(schema_dir.glob("*.schema.json"))]
    assert len(schemas) == 3
    for schema in schemas:
        jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.validate({"schema_version": 1, "version": "app-current", "rsync_completed_at": "2025-01-01T00:00:00Z", "mounts": [{"source": "/app", "target": "/app"}], "symlinks": []}, schemas[2])
    jsonschema.validate([{"role": "user", "content": "hello"}], schemas[0])
    jsonschema.validate({"schema_version": 1, "request_id": "req-1", "operation": "status", "agent_id": "agent-1"}, schemas[1])


def test_cleanup_agents_is_global_validated_operation():
    request = {
        "schema_version": 1,
        "operation": "cleanup_agents",
        "request_id": "req-1",
        "retention_days": 30,
        "dry_run": True,
        "include_unresolved_questions": False,
        "include_unacknowledged_submissions": False,
    }
    assert validate_request(request) == request
    with pytest.raises(RemoteProtocolError, match="Invalid fields"):
        validate_request({**request, "agent_id": "agent-1"})
    with pytest.raises(RemoteProtocolError, match="retention_days"):
        validate_request({**request, "retention_days": -1})


def test_project_repository_lookup_request_validation():
    request = {"schema_version": 1, "operation": "get_project_repository", "request_id": "req-1", "source_path": "/work/project"}
    assert validate_request(request) == request
    with pytest.raises(RemoteProtocolError, match="Invalid project source path"):
        validate_request({**request, "source_path": "../other"})


def test_review_replies_request_validation():
    request = {
        "schema_version": 1,
        "operation": "review_replies",
        "request_id": "req-1",
        "repo_path": "/repo",
        "unacknowledged_only": False,
    }
    assert validate_request(request) == request
    with pytest.raises(RemoteProtocolError, match="unacknowledged_only must be boolean"):
        validate_request({**request, "unacknowledged_only": "yes"})


def _request(**overrides):
    request = {
        "schema_version": 1,
        "operation": "status",
        "request_id": "req-1",
        "agent_id": "agent-1",
    }
    request.update(overrides)
    return request


def test_validates_allowlisted_operations_and_rejects_extra_fields() -> None:
    assert validate_request(_request())["operation"] == "status"
    with pytest.raises(RemoteProtocolError, match="Unknown remote operation"):
        validate_request(_request(operation="exec", command="id"))
    with pytest.raises(RemoteProtocolError, match="Invalid fields"):
        validate_request(_request(command="id"))


def test_validates_set_tools_operation_and_rejects_invalid_tool_lists() -> None:
    request = {
        "schema_version": 1,
        "operation": "set_tools",
        "request_id": "req-1",
        "agent_id": "agent-1",
        "tools": ["mcp_example"],
    }
    assert validate_request(request) == request
    for tools in (["../bad"], ["mcp_a", "mcp_a"], "mcp_a", [1]):
        with pytest.raises(RemoteProtocolError, match="MCP module"):
            validate_request({**request, "tools": tools})


def test_validates_acknowledge_patch_applied_operation() -> None:
    request = {
        "schema_version": 1,
        "operation": "acknowledge_patch_applied",
        "request_id": "req-1",
        "agent_id": "agent-1",
    }
    assert validate_request(request) == request
    with pytest.raises(RemoteProtocolError, match="Invalid fields"):
        validate_request({**request, "head": "caller-selected"})


def test_validates_prepare_upload_operation() -> None:
    request = {
        "schema_version": 1,
        "operation": "prepare_upload",
        "request_id": "req-1",
        "upload_id": "upload-1",
    }
    assert validate_request(request) == request
    with pytest.raises(RemoteProtocolError, match="Invalid fields"):
        validate_request({**request, "remote_path": "/tmp/upload"})


def test_validates_identifiers_and_bounded_operation_fields() -> None:
    with pytest.raises(RemoteProtocolError, match="request_id"):
        validate_request(_request(request_id="../bad"))
    with pytest.raises(RemoteProtocolError, match="between"):
        validate_request(
            {
                "schema_version": 1,
                "operation": "logs",
                "request_id": "req-1",
                "agent_id": "agent-1",
                "max_bytes": 10_000_000,
            }
        )


def test_dispatch_validates_request_and_wraps_handler_result() -> None:
    from remote_agent_protocol import dispatch_request

    response = dispatch_request(
        _request(),
        {"status": lambda request: {"agent_id": request["agent_id"], "state": "running"}},
    )

    assert response == {
        "schema_version": 1,
        "request_id": "req-1",
        "ok": True,
        "result": {"agent_id": "agent-1", "state": "running"},
        "error": None,
    }


def test_dispatch_rejects_missing_operation_handler() -> None:
    from remote_agent_protocol import dispatch_request

    with pytest.raises(RemoteProtocolError, match="unavailable"):
        dispatch_request(_request(), {})


def test_client_uses_fixed_ssh_command_and_checks_response(monkeypatch) -> None:
    calls = []
    response = {
        "schema_version": 1,
        "request_id": "req-1",
        "ok": True,
        "result": {"status": "running"},
        "error": None,
    }

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(response).encode(), stderr=b"")

    monkeypatch.setattr("remote_agent_protocol.subprocess.run", fake_run)
    client = RemoteAgentClient(RemoteAgentConfig("beep", "/srv/tgent"))

    result = client.request(_request())

    assert result["result"] == {"status": "running"}
    argv, kwargs = calls[0]
    assert argv == (
        "ssh",
        "beep",
        "cd /srv/tgent/app && /srv/tgent/app/.venv/bin/python "
        "-m remote_agent_service --base-dir /srv/tgent --stdio-v1",
    )
    assert kwargs["input"].endswith(bytes((10,)))
    assert json.loads(kwargs["input"]) == _request()
    assert kwargs["check"] is False


def test_client_rejects_oversized_request_before_ssh(monkeypatch) -> None:
    called = False

    def fake_run(*_args, **_kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr("remote_agent_protocol.subprocess.run", fake_run)
    client = RemoteAgentClient(RemoteAgentConfig("beep", "/srv/tgent"))
    request = {
        "schema_version": 1,
        "operation": "start",
        "request_id": "req-1",
        "upload_id": "upload-1",
        "request": {"task": "x" * MAX_REQUEST_BYTES},
    }

    with pytest.raises(RemoteProtocolError, match="size limit"):
        client.request(request)
    assert not called


def test_client_reports_bounded_ssh_stderr_on_failure(monkeypatch) -> None:
    stderr = b"ssh: connect to host beep port 22: Connection refused"
    monkeypatch.setattr(
        "remote_agent_protocol.subprocess.run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(
            argv, 255, stdout=b"", stderr=stderr
        ),
    )
    client = RemoteAgentClient(RemoteAgentConfig("beep", "/srv/tgent"))

    with pytest.raises(RemoteProtocolError, match="Connection refused"):
        client.request(_request())


def test_client_rejects_mismatched_response_id(monkeypatch) -> None:
    response = {
        "schema_version": 1,
        "request_id": "different",
        "ok": True,
        "result": None,
        "error": None,
    }
    monkeypatch.setattr(
        "remote_agent_protocol.subprocess.run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps(response).encode(), stderr=b""
        ),
    )
    client = RemoteAgentClient(RemoteAgentConfig("beep", "/srv/tgent"))

    with pytest.raises(RemoteProtocolError, match="does not match"):
        client.request(_request())
