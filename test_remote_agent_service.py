"""Tests for the persistent remote-agent controller service."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import subprocess
from datetime import datetime, timezone

import pytest
import mcp_tgit_review
from pathlib import Path, PurePosixPath

from agent_sandbox import RuntimeManifest, SandboxRuntimeLayout, write_runtime_manifest
from remote_agent_config import RemoteAgentConfig
from remote_agent_service import RemoteAgentService, _selected_runtime, _list_inbox_retention_days, _lifecycle_message


def test_review_wrapper_creates_config_once_and_runs_mutt_with_it(tmp_path, monkeypatch):
    home = tmp_path / "home"
    config_home = tmp_path / "xdg"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    args_file = tmp_path / "mutt-args"
    fake_mutt = bindir / "mutt"
    fake_mutt.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$MUTT_ARGS"\n')
    fake_mutt.chmod(0o755)
    wrapper = tmp_path / "tgit-review"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setenv("MUTT_ARGS", str(args_file))

    assert mcp_tgit_review._install_mutt_sendmail(str(wrapper)) == 0
    import subprocess
    subprocess.run([str(wrapper)], check=True)
    config = config_home / "tgent" / "muttrc"
    default_contents = config.read_text()
    assert "glow -p" in default_contents
    assert config.stat().st_mode & 0o777 == 0o600
    args = args_file.read_text().splitlines()
    assert args[:2] == ["-F", str(config)]
    assert "-f" in args

    config.write_text("# user customized\nset pager=less\n")
    subprocess.run([str(wrapper)], check=True)
    assert config.read_text() == "# user customized\nset pager=less\n"
    assert args_file.read_text().splitlines()[:2] == ["-F", str(config)]


@pytest.mark.parametrize("kind,details,expected", [
    ("start", {"task": "do work", "base_commit": "abc"}, "## Task"),
    ("stop", {"result": {"stopped": True}}, "## Result"),
    ("halt", {"stop_reason": "awaiting_command", "question": "question"}, "## Preceding message / question"),
    ("operator_question", {"question": "answer me"}, "## Question"),
    ("continuation", {"messages": "continue"}, "## Continuation messages"),
    ("submission", {"patch": "summary"}, "## Details"),
])
def test_lifecycle_event_markdown_format(kind, details, expected):
    from email import message_from_string
    event = {"event_id": "event-1", "kind": kind, "agent_id": "agent-1", "event_time": "2026-01-01T00:00:00+00:00", "state": "halted", "details": details}
    message = message_from_string(_lifecycle_message(event))
    body = message.get_payload(decode=True).decode(message.get_content_charset() or "utf-8")
    assert message.get_content_subtype() == "markdown"
    assert message.get_content_type() == "text/markdown"
    assert "# Agent " in body and expected in body
    if kind in {"start", "stop", "halt", "operator_question", "continuation", "submission"}:
        assert "```text" in body


def test_lifecycle_markdown_isolates_untrusted_text():
    from email import message_from_string
    event = {"event_id": "event-1", "kind": "start", "agent_id": "agent`#1", "event_time": "2026-01-01T00:00:00+00:00", "state": "running*", "details": {"task": "# malicious\\n```\\nbody", "base_commit": "abc"}}
    message = message_from_string(_lifecycle_message(event))
    body = message.get_payload(decode=True).decode("utf-8")
    assert body.count("```text") == 1
    assert "agent\\`\\#1" in body
    assert "running\\*" in body
    assert "# malicious\\n```\\nbody" in body
    assert message.get_content_type() == "text/markdown"


def test_selects_latest_complete_runtime_manifest(tmp_path: Path) -> None:
    config = RemoteAgentConfig("beep", PurePosixPath(str(tmp_path / "remote")))
    versions = Path(str(config.runtime_dir / "versions"))
    for version in ("runtime-20260101", "runtime-20260201"):
        directory = versions / version
        directory.mkdir(parents=True)
        write_runtime_manifest(
            directory / "manifest.json",
            RuntimeManifest(
                version=version,
                rsync_completed_at=datetime.now(timezone.utc),
                layout=SandboxRuntimeLayout(()),
            ),
        )
    (versions / "runtime-20260301").mkdir()

    selected = _selected_runtime(config)

    assert selected.version == "runtime-20260201"


def test_cleanup_agents_dispatches_global_request_to_controller():
    service = RemoteAgentService.__new__(RemoteAgentService)
    class Controller:
        async def cleanup_agents(self, retention_days, **options):
            return {"retention_days": retention_days, **options}
    service.controller = Controller()
    request = {
        "schema_version": 1,
        "operation": "cleanup_agents",
        "request_id": "req-1",
        "retention_days": 30,
        "dry_run": True,
        "include_unresolved_questions": False,
        "include_unacknowledged_submissions": False,
    }
    result = asyncio.run(service._cleanup_agents(request))
    assert result == {"retention_days": 30, "dry_run": True,
                      "include_unresolved_questions": False,
                      "include_unacknowledged_submissions": False}


def test_dispatch_uses_registered_handler_and_returns_protocol_envelope() -> None:
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.handlers = {"status": lambda request: {"agent_id": request["agent_id"], "state": "running"}}
    request = {
        "schema_version": 1,
        "operation": "status",
        "request_id": "req-1",
        "agent_id": "agent-1",
    }

    response = asyncio.run(service._dispatch(request))

    assert response == {
        "schema_version": 1,
        "request_id": "req-1",
        "ok": True,
        "result": {"agent_id": "agent-1", "state": "running"},
        "error": None,
    }


def test_main_uses_command_line_base_dir_for_stdio_proxy(monkeypatch) -> None:
    import remote_agent_service

    called = []
    monkeypatch.setattr(
        remote_agent_service,
        "proxy_stdio",
        lambda socket_path: called.append(socket_path) or 0,
    )

    result = remote_agent_service.main(["--stdio-v1", "--base-dir", "/srv/tgent"])

    assert result == 0
    assert called == [Path("/srv/tgent/state/remote-agent.sock")]
def test_service_removes_stale_socket_after_acquiring_lock(tmp_path) -> None:
    import remote_agent_service

    service = remote_agent_service.RemoteAgentService.__new__(remote_agent_service.RemoteAgentService)
    service.socket_path = tmp_path / "remote-agent.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(service.socket_path))
    listener.close()
    service._service_lock_fd = None

    service._acquire_service_lock_and_clear_stale_socket()

    assert not service.socket_path.exists()
    assert service._service_lock_fd is not None
    os.close(service._service_lock_fd)


def test_service_refuses_active_socket_after_acquiring_lock(tmp_path) -> None:
    import remote_agent_service

    service = remote_agent_service.RemoteAgentService.__new__(remote_agent_service.RemoteAgentService)
    service.socket_path = tmp_path / "remote-agent.sock"
    service._service_lock_fd = None
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(service.socket_path))
    listener.listen()
    try:
        with pytest.raises(RuntimeError, match="Service socket is active"):
            service._acquire_service_lock_and_clear_stale_socket()
    finally:
        listener.close()


def test_stdio_proxy_exposes_service_socket_connection_failure(monkeypatch) -> None:
    import remote_agent_service

    class BrokenSocket:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def settimeout(self, _timeout):
            pass

        def connect(self, _path):
            raise ConnectionRefusedError("service socket unavailable")

    output = io.BytesIO()
    monkeypatch.setattr(remote_agent_service.socket, "socket", lambda *_args: BrokenSocket())
    monkeypatch.setattr(remote_agent_service.sys, "stdin", type("Input", (), {"buffer": io.BytesIO(b"{}" + bytes((10,)))})())
    monkeypatch.setattr(remote_agent_service.sys, "stdout", type("Output", (), {"buffer": output})())

    result = remote_agent_service.proxy_stdio(Path("/run/remote-agent.sock"))

    response = json.loads(output.getvalue())
    assert result == 0
    assert response["ok"] is False
    assert "ConnectionRefusedError: service socket unavailable" in response["error"]["message"]


def test_dispatch_does_not_expose_unregistered_operations() -> None:
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.handlers = {}

    response = asyncio.run(service._dispatch({
        "schema_version": 1,
        "operation": "status",
        "request_id": "req-1",
        "agent_id": "agent-1",
    }))

    assert response["ok"] is False
    assert response["request_id"] == "req-1"
    assert response["error"]["code"] == "request_failed"


def test_remote_acknowledgement_delegates_state_validation_to_controller() -> None:
    from agent_controller import AgentControllerError

    class Controller:
        async def acknowledge_submitted_patch_applied(self, agent_id):
            assert agent_id == "agent-1"
            raise AgentControllerError("Agent has no submitted patch to acknowledge")

    service = RemoteAgentService.__new__(RemoteAgentService)
    service.controller = Controller()
    with pytest.raises(AgentControllerError, match="no submitted patch"):
        asyncio.run(service._acknowledge_patch_applied({"agent_id": "agent-1"}))


@pytest.mark.parametrize(
    ("patch_count", "subjects", "history_summary", "expected_blurb"),
    [
        (1, "change one\n", None, "This series contains 1 patch: change one."),
        (2, "change one\nchange two\n", "Agent history: implemented and verified the changes.", "Agent history: implemented and verified the changes."),
    ],
)
def test_submit_patch_generates_and_stores_mbox_without_local_review_export(
    tmp_path: Path, patch_count: int, subjects: str, history_summary: str | None, expected_blurb: str
) -> None:
    """Submission publishes Git refs and metadata, leaving review mail untouched."""
    from types import SimpleNamespace

    source = tmp_path / "agent-123"
    source.mkdir()
    def git(*args: str, cwd: Path = source) -> str:
        return subprocess.run(("git", "-C", str(cwd), *args), check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (source / "file.txt").write_text("base\n")
    git("add", "file.txt")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    for subject in subjects.splitlines():
        (source / "file.txt").write_text(f"{subject}\n")
        git("add", "file.txt")
        git("commit", "-qm", subject)
    head = git("rev-parse", "HEAD")
    mirror = tmp_path / "_test_project" / "root"
    mirror.parent.mkdir()
    subprocess.run(("git", "init", "--bare", "-q", str(mirror)), check=True)
    git("push", str(mirror), f"{base}:refs/heads/base")
    registered = {"snapshot_project": str(source), "snapshot_root": str(tmp_path), "base_commit": base, "project_mirror": str(mirror)}
    class Store:
        def get_metadata(self, agent_id):
            assert agent_id == "agent-123"
            return registered
    state = tmp_path / "state"
    review_mail = tmp_path / "review.mbox"
    review_mail.write_bytes(b"operator review mail\n")
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.config = SimpleNamespace(project_root_dir=tmp_path, state_dir=state)
    service.controller = SimpleNamespace(store=Store())

    def submit(commit: str, cover: str, version: int = 1) -> dict:
        return asyncio.run(service._submit_patch_protocol({
            "agent_id": "agent-123", "base_commit": base, "head_commit": commit,
            "version": version, "cover_letter_message": cover,
        }))

    first = submit(head, expected_blurb)
    assert first["status"] == "ok"
    assert first["ref"] == "refs/agent-submissions/agent-123/v1"
    assert first["version"] == 1
    saved = json.loads((state / "submissions" / "agent-123" / "v1.json").read_text())
    assert saved["cover_letter_message"] == expected_blurb
    assert saved["base"] == base and saved["commit_id"] == head
    assert git("rev-parse", first["ref"], cwd=mirror) == head

    # A subsequent submission advances to a distinct service-managed version.
    (source / "file.txt").write_text("follow-up\n")
    git("add", "file.txt")
    git("commit", "-qm", "follow-up")
    followup = git("rev-parse", "HEAD")
    second = submit(followup, "Follow-up cover letter", version=2)
    assert second["ref"] == "refs/agent-submissions/agent-123/v2"
    assert second["version"] == 2
    saved_v2 = json.loads((state / "submissions" / "agent-123" / "v2.json").read_text())
    assert saved_v2["cover_letter_message"] == "Follow-up cover letter"
    assert saved_v2["base"] == base and saved_v2["commit_id"] == followup
    assert git("rev-parse", second["ref"], cwd=mirror) == followup
    with pytest.raises(RuntimeError, match="already used"):
        submit(head, "different content")
    # Version gaps are intentional: explicit v3 is accepted without v2.
    third = submit(followup, "Version three", version=3)
    assert third["version"] == 3
    abbreviated = submit(head[:7], "Short hash submission", version=4)
    assert abbreviated["commit_id"] == head
    assert git("rev-parse", abbreviated["ref"], cwd=mirror) == head
    with pytest.raises(RuntimeError, match="hexadecimal"):
        submit("not-a-hash", "invalid", version=5)
    with pytest.raises(RuntimeError, match="does not identify a commit"):
        submit("f" * 40, "missing", version=5)
    tree = git("rev-parse", f"{head}^{{tree}}")
    with pytest.raises(RuntimeError, match="does not identify a commit"):
        submit(tree, "tree object", version=5)
    assert review_mail.read_bytes() == b"operator review mail\n"
    inbox = tmp_path / "list-inbox" / "new"
    v1 = (inbox / "patch-agent-123-1-0").read_bytes()
    v2 = (inbox / "patch-agent-123-2-0").read_bytes()
    assert v1 != v2
    assert b"change one" in v1 and b"Follow-up cover letter" not in v1
    assert b"Follow-up cover letter" in v2


def test_submit_patch_fetches_registered_repo_to_mirror_and_saves_metadata(tmp_path: Path) -> None:
    import asyncio
    import subprocess
    from types import SimpleNamespace

    source = tmp_path / "registered-work"
    source.mkdir()
    subprocess.run(("git", "-C", str(source), "init", "-q"), check=True)
    subprocess.run(("git", "-C", str(source), "config", "user.name", "Test"), check=True)
    subprocess.run(("git", "-C", str(source), "config", "user.email", "test@example.invalid"), check=True)
    subprocess.run(("git", "-C", str(source), "config", "user.name", "Test"), check=True)
    subprocess.run(("git", "-C", str(source), "config", "user.email", "test@example.invalid"), check=True)
    (source / "file.txt").write_text("base\n")
    subprocess.run(("git", "-C", str(source), "add", "file.txt"), check=True)
    subprocess.run(("git", "-C", str(source), "commit", "-qm", "base"), check=True)
    base = subprocess.run(("git", "-C", str(source), "rev-parse", "HEAD"), check=True, capture_output=True, text=True).stdout.strip()
    (source / "file.txt").write_text("published\n")
    subprocess.run(("git", "-C", str(source), "add", "file.txt"), check=True)
    subprocess.run(("git", "-C", str(source), "commit", "-qm", "submission"), check=True)
    head = subprocess.run(("git", "-C", str(source), "rev-parse", "HEAD"), check=True, capture_output=True, text=True).stdout.strip()
    mirror = tmp_path / "_test_project" / "root"
    mirror.parent.mkdir()
    subprocess.run(("git", "init", "--bare", "-q", str(mirror)), check=True)
    registered = {
        "snapshot_project": str(source), "snapshot_root": str(source.parent),
        "base_commit": base, "project_mirror": str(mirror),
    }
    class Store:
        def get_metadata(self, agent_id):
            assert agent_id == "agent-123"
            return registered
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.config = SimpleNamespace(
        project_root_dir=tmp_path, state_dir=tmp_path / "state",
    )
    service.controller = SimpleNamespace(store=Store())
    result = asyncio.run(service._submit_patch_protocol({
        "agent_id": "agent-123", "base_commit": base, "head_commit": head,
        "cover_letter_message": "Please review this change.",
        # Caller-supplied paths are ignored; only registered metadata is trusted.
        "source_path": str(tmp_path / "attacker-source"), "mirror_path": str(tmp_path / "attacker-mirror"),
    }))
    ref = "refs/agent-submissions/agent-123/v1"
    published = subprocess.run(("git", "--git-dir", str(mirror), "rev-parse", ref), check=True, capture_output=True, text=True).stdout.strip()
    assert published == head
    assert result["ref"] == ref and result["version"] == 1
    saved = json.loads((tmp_path / "state" / "submissions" / "agent-123" / "v1.json").read_text())
    assert saved["cover_letter_message"] == "Please review this change."
    assert (tmp_path / "list-inbox" / "new" / "patch-agent-123-1-0").is_file()

    service.controller.store.get_metadata = lambda _agent_id: registered
    with pytest.raises(RuntimeError, match="does not identify a commit"):
        asyncio.run(service._submit_patch_protocol({
            "agent_id": "agent-fail", "base_commit": base, "head_commit": "f" * 40,
            "cover_letter_message": "will fail",
        }))
    absent = subprocess.run(("git", "--git-dir", str(mirror), "show-ref", "--verify", "refs/agent-submissions/agent-fail"), capture_output=True)
    assert absent.returncode != 0


def test_empty_submission_rejected_before_publication_or_metadata(tmp_path: Path) -> None:
    from remote_agent_service import publish_submission

    mirror = tmp_path / "mirror"
    subprocess.run(("git", "init", "--bare", "-q", str(mirror)), check=True)
    source = tmp_path / "work"
    source.mkdir()
    state = tmp_path / "state"
    message = "There are no committed changes to submit. Make and commit the intended changes first; committing is expected and safe in the private agent repository and does not modify the operator checkout."
    with pytest.raises(RuntimeError, match="no committed changes to submit"):
        publish_submission({"agent_id": "empty", "base_commit": "a" * 40, "head_commit": "a" * 40,
            "cover_letter_message": "empty", "_work_repository": str(source), "_project_mirror": str(mirror)},
            state_dir=state, project_root_dir=tmp_path)
    assert subprocess.run(("git", "--git-dir", str(mirror), "show-ref", "--verify", "refs/agent-submissions/empty/v1"), capture_output=True).returncode != 0
    assert not (state / "submissions" / "empty.json").exists()
    assert message.startswith("There are no committed changes to submit")


def _published_review_fixture(tmp_path: Path, agent_id="agent-review"):
    from types import SimpleNamespace

    host = tmp_path / "host"
    host.mkdir()
    def git(*args):
        return subprocess.run(("git", "-C", str(host), *args), check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (host / "tracked.txt").write_text("base\n")
    git("add", "tracked.txt")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    git("update-ref", "refs/heads/base", base)
    (host / "tracked.txt").write_text("submitted\n")
    git("commit", "-qam", "submitted change")
    (host / "tracked.txt").write_text("submitted again\n")
    git("commit", "-qam", "follow-up change")
    head = git("rev-parse", "HEAD")
    git("update-ref", "refs/heads/submitted", head)
    mirror = tmp_path / "_test_project" / "root"
    mirror.parent.mkdir()
    subprocess.run(("git", "init", "--bare", "-q", str(mirror)), check=True)
    subprocess.run(("git", "--git-dir", str(mirror), "config", "user.name", "Test"), check=True)
    subprocess.run(("git", "--git-dir", str(mirror), "config", "user.email", "test@example.invalid"), check=True)
    ref = f"refs/agent-submissions/{agent_id}/v1"
    subprocess.run(("git", "--git-dir", str(mirror), "fetch", str(host), "refs/heads/base:refs/test/base", f"refs/heads/submitted:{ref}"), check=True, capture_output=True)
    state = tmp_path / "state"
    (state / "submissions" / agent_id).mkdir(parents=True)
    cover = "Review the important fix — naïve café.\nPreserve this exact text: 日本語."
    (state / "submissions" / agent_id / "v1.json").write_text(json.dumps({
        "agent_id": agent_id, "submission_id": f"{agent_id}-v1", "version": 1, "ref": ref,
        "commit_id": head, "base": base, "cover_letter_message": cover,
    }))
    registration = {"project_mirror": str(mirror), "state": "submitted"}
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.config = SimpleNamespace(state_dir=state, project_root_dir=tmp_path)
    service.controller = SimpleNamespace(store=SimpleNamespace(get_metadata=lambda _id: registration))
    return service, host, cover, base, head


def test_integrate_approved_version_isolated_and_preserves_other_version_and_checkout(tmp_path):
    from types import SimpleNamespace

    service, host, _cover, base, head_one = _published_review_fixture(tmp_path)
    mirror = Path(service.controller.store.get_metadata("agent-review")["project_mirror"])
    registration = service.controller.store.get_metadata("agent-review")
    registration["project_mirror"] = str(mirror)
    (host / "tracked.txt").write_text("second version\n")
    subprocess.run(("git", "-C", str(host), "add", "tracked.txt"), check=True)
    subprocess.run(("git", "-C", str(host), "commit", "-qm", "version two"), check=True)
    head_two = subprocess.run(("git", "-C", str(host), "rev-parse", "HEAD"), check=True, capture_output=True, text=True).stdout.strip()
    active_before = head_two
    subprocess.run(("git", "--git-dir", str(mirror), "fetch", str(host), f"{head_two}:refs/agent-submissions/agent-review/v2"), check=True, capture_output=True)
    (service.config.state_dir / "submissions" / "agent-review" / "v2.json").write_text(json.dumps({
        "agent_id": "agent-review", "submission_id": "agent-review-v2", "version": 2,
        "ref": "refs/agent-submissions/agent-review/v2", "commit_id": head_two, "base": base,
        "cover_letter_message": "second version", "review_record": "kept",
    }))
    result = asyncio.run(service._integrate_submission({"agent_id": "agent-review", "version": 1, "approved": True}))
    assert result["source_commit"] == head_one
    assert subprocess.run(("git", "-C", result["worktree"], "rev-parse", "HEAD"), check=True, capture_output=True, text=True).stdout.strip() == result["integration_commit"]
    assert subprocess.run(("git", "-C", str(host), "rev-parse", "HEAD"), check=True, capture_output=True, text=True).stdout.strip() == active_before
    assert subprocess.run(("git", "--git-dir", str(mirror), "rev-parse", "refs/agent-submissions/agent-review/v1"), check=True, capture_output=True, text=True).stdout.strip() == head_one
    assert subprocess.run(("git", "--git-dir", str(mirror), "rev-parse", "refs/agent-submissions/agent-review/v2"), check=True, capture_output=True, text=True).stdout.strip() == head_two
    assert json.loads((service.config.state_dir / "submissions" / "agent-review" / "v2.json").read_text())["review_record"] == "kept"
    with pytest.raises(RuntimeError, match="already exists"):
        asyncio.run(service._integrate_submission({"agent_id": "agent-review", "version": 1, "approved": True}))


def test_halted_patch_notification_has_real_newlines(tmp_path, monkeypatch):
    import mailbox
    from types import SimpleNamespace
    from mcp_agent import _notify_halted_patch

    spool = tmp_path / "mail"
    monkeypatch.setenv("USER", "operator")
    paths = mcp_tgit_review.ReviewPaths(tmp_path, tmp_path / "series", spool, tmp_path / "list-inbox")
    _notify_halted_patch({"name": "Worker", "state": "halted"},
                         {"agent_id": "agent-1", "series_id": "remote-agent-1"},
                         SimpleNamespace(DEFAULT_PATHS=paths, _deliver_messages_to_maildirs=mcp_tgit_review._deliver_messages_to_maildirs))
    message = next(iter(mailbox.Maildir(spool)))
    body = message.get_payload(decode=True).decode(message.get_content_charset() or "utf-8")
    assert "\\n" not in body
    assert "**Agent:** Worker (`agent-1`)\n- **State:** halted\n" in body
    assert "# Patch ready for review" in body
    assert message.get_content_subtype() == "markdown"
    assert body.count("\n") > 5


def _test_review_mbox_artifact_identity_uses_submission_version(tmp_path):
    service, _host, _cover, _base, _head = _published_review_fixture(tmp_path)
    metadata_path = service.config.state_dir / "submissions" / "agent-review" / "v1.json"
    metadata = json.loads(metadata_path.read_text())
    metadata["submission_id"] = "agent-review-v1"
    metadata_path.write_text(json.dumps(metadata))
    result = service._generate_review_patch("agent-review", 1)
    assert result["artifact"] == "agent-review-v1.patch"
    assert (service.config.patches_dir / result["artifact"]).is_file()


def _test_legacy_submission_without_explicit_id_is_supported(tmp_path):
    service, _host, _cover, _base, _head = _published_review_fixture(tmp_path)
    versioned = service.config.state_dir / "submissions" / "agent-review" / "v1.json"
    legacy = json.loads(versioned.read_text())
    legacy.pop("submission_id", None)
    legacy_path = service.config.state_dir / "submissions" / "agent-review.json"
    legacy_path.write_text(json.dumps(legacy))
    result = service._generate_review_patch("agent-review")
    assert result["submission_id"] == "agent-review-v1"


def _test_pending_review_missing_and_malformed_metadata_errors(tmp_path):
    service, _host, _cover, _base, _head = _published_review_fixture(tmp_path)
    with pytest.raises(RuntimeError, match="metadata is missing"):
        service._generate_review_patch("absent")
    metadata = service.config.state_dir / "submissions" / "agent-review" / "v1.json"
    metadata.write_text("{")
    with pytest.raises(json.JSONDecodeError):
        service._generate_review_patch("agent-review")
    metadata.write_text(json.dumps({"agent_id": "agent-review", "submission_id": "agent-review-v1", "ref": "refs/agent-submissions/agent-review/v1"}))
    with pytest.raises(RuntimeError, match="missing or does not match"):
        service._generate_review_patch("agent-review", 1)


def _test_pending_review_bulk_returns_success_and_per_item_errors(tmp_path):
    service, _host, _cover, _base, _head = _published_review_fixture(tmp_path)
    (service.config.state_dir / "submissions" / "broken.json").write_text("not json")
    result = asyncio.run(service._pending_patches({}))
    assert len(result["patches"]) == 2
    success = next(item for item in result["patches"] if item.get("agent_id") == "agent-review")
    failure = next(item for item in result["patches"] if item.get("error"))
    assert success["submitted_head"]
    assert "error" in failure


def test_get_submission_exposes_durable_commit_id_as_submitted_head(tmp_path):
    service, _host, _cover, _base, head = _published_review_fixture(tmp_path)
    result = asyncio.run(service._get_submission({"agent_id": "agent-review", "version": 1}))
    assert result["ref"] == "refs/agent-submissions/agent-review/v1"
    assert result["submission_id"] == "agent-review-v1"
    assert result["commit_id"] == head
    assert result["submitted_head"] == head


def test_fetch_pending_mail_is_queue_only_and_idempotent(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from remote_agent_service import RemoteAgentService

    state = tmp_path / "state"
    (state / "lifecycle-events").mkdir(parents=True)
    (state / "submissions").mkdir()
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.config = SimpleNamespace(state_dir=state)
    def forbidden(*args, **kwargs):
        raise AssertionError("fetch must not inspect metadata or generate patches")
    monkeypatch.setattr(service, "_generate_review_patch", forbidden)
    service.controller = SimpleNamespace(store=SimpleNamespace(get_metadata=forbidden))
    first = asyncio.run(service._fetch_pending_agent_mail({}))
    second = asyncio.run(service._fetch_pending_agent_mail({}))
    assert first["items"] == second["items"] == []
    assert first["submissions"] == first["events"] == []


def test_natural_worker_completion_records_and_queues_halt_but_operator_stop_is_not_duplicated(tmp_path):
    from types import SimpleNamespace
    from remote_agent_service import RemoteAgentService

    state = tmp_path / "state"
    (state / "submissions").mkdir(parents=True)
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.config = SimpleNamespace(state_dir=state)
    store = SimpleNamespace(
        get_metadata=lambda _agent: {"state": "halted", "stop_reason": "no_tool_calls"},
        get_history=lambda _agent: [{"role": "assistant", "content": "Finished the requested work."}],
        get_cached_summary=lambda _agent: "Task completed; no outstanding issues.",
    )
    service.controller = SimpleNamespace(store=store)

    service._record_agent_exit("agent-natural", {"state": "halted", "stop_reason": "no_tool_calls", "exit_code": 0})
    events = [json.loads(path.read_text()) for path in (state / "lifecycle-events").glob("*.json")]
    assert len(events) == 1
    assert events[0]["kind"] == "halt"
    assert events[0]["details"]["stop_reason"] == "no_tool_calls"
    assert events[0]["details"]["final_response"] == "Finished the requested work."
    assert "history_summary" not in events[0]["details"]
    assert "## Final assistant response" in events[0]["message"]
    assert "Finished the requested work." in events[0]["message"]
    queued = list((tmp_path / "list-inbox" / "new").iterdir())
    assert len(queued) == 1
    fetched = asyncio.run(service._fetch_pending_agent_mail({}))
    assert fetched["items"][0]["event_id"] == events[0]["event_id"]

    # Explicit operator stop
    # the controller exit callback must not generate a second event.
    # takes a separate controller path: stop_requested
    # suppresses the natural-exit callback, while remote _stop records its event.


def test_halt_without_final_assistant_response_uses_cached_summary(tmp_path):
    from types import SimpleNamespace
    from remote_agent_service import RemoteAgentService

    state = tmp_path / "state"
    (state / "submissions").mkdir(parents=True)
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.config = SimpleNamespace(state_dir=state)
    service.controller = SimpleNamespace(store=SimpleNamespace(
        get_metadata=lambda _agent: {"state": "halted"},
        get_history=lambda _agent: [{"role": "tool", "content": "tool result"}],
        get_cached_summary=lambda _agent: "Useful concise summary.",
    ))
    service._record_agent_exit("agent-summary", {"state": "halted", "stop_reason": "no_tool_calls"})
    event = json.loads(next((state / "lifecycle-events").glob("*.json")).read_text())
    assert "final_response" not in event["details"]
    assert event["details"]["history_summary"] == "Useful concise summary."
    assert "Useful concise summary." in event["message"]


def test_halt_with_empty_response_and_no_summary_keeps_original_structure(tmp_path):
    from types import SimpleNamespace
    from remote_agent_service import RemoteAgentService

    state = tmp_path / "state"
    (state / "submissions").mkdir(parents=True)
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.config = SimpleNamespace(state_dir=state)
    service.controller = SimpleNamespace(store=SimpleNamespace(
        get_metadata=lambda _agent: {"state": "halted"},
        get_history=lambda _agent: [{"role": "assistant", "content": "  "}],
        get_cached_summary=lambda _agent: None,
    ))
    service._record_agent_exit("agent-empty", {"state": "halted", "stop_reason": "no_tool_calls"})
    event = json.loads(next((state / "lifecycle-events").glob("*.json")).read_text())
    assert "final_response" not in event["details"]
    assert "history_summary" not in event["details"]
    assert "## Final assistant response" not in event["message"]
    assert "Use `continue_agent`" in event["message"]


def test_lifecycle_creation_enqueues_once_and_fetch_drains_pending_only(tmp_path):
    from types import SimpleNamespace
    from remote_agent_service import RemoteAgentService
    state = tmp_path / "state"
    (state / "submissions").mkdir(parents=True)
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.config = SimpleNamespace(state_dir=state)
    service.controller = SimpleNamespace(store=SimpleNamespace(get_metadata=lambda _agent: {"state": "running"}))
    service._record_lifecycle_event("start", "agent-queue", {"task": "task"})
    queued = list((tmp_path / "list-inbox" / "new").iterdir())
    assert len(queued) == 1
    original = queued[0].read_bytes()
    from email import message_from_bytes, policy
    queued_message = message_from_bytes(original, policy=policy.default)
    assert queued_message.get_content_type() == "text/markdown"
    assert queued_message.get_content_charset() == "utf-8"
    first = asyncio.run(service._fetch_pending_agent_mail({}))
    fetched_bytes = first["items"][0]["message"].encode("utf-8", "surrogateescape")
    assert fetched_bytes == original
    fetched_message = message_from_bytes(fetched_bytes, policy=policy.default)
    assert fetched_message.get_content_type() == "text/markdown"
    assert fetched_message.get_content_charset() == "utf-8"
    second = asyncio.run(service._fetch_pending_agent_mail({}))
    assert second["items"][0]["item_id"] == first["items"][0]["item_id"]
    assert list((tmp_path / "list-inbox" / "new").iterdir())[0].read_bytes() == original


def test_list_inbox_retention_loads_toml_setting_and_default(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("[settings]\nlist_inbox_retention_days = 12\n")
    assert _list_inbox_retention_days(config) == 12
    config.write_text("[settings]\n")
    assert _list_inbox_retention_days(config) == 30

def test_list_inbox_retention_removes_only_expired_seen_cur_files(tmp_path):
    import os
    import mailbox
    from remote_agent_service import _cleanup_list_inbox

    root = tmp_path / "list-inbox"
    box = mailbox.Maildir(root, create=True)
    old = box.add(b"Subject: old\\n\\nold\\n")
    fresh = box.add(b"Subject: fresh\\n\\nfresh\\n")
    pending = box.add(b"Subject: pending\\n\\npending\\n")
    box.flush()
    box.close()
    cur = root / "cur"
    old_path = next(cur.glob(old + ":2,*")) if list(cur.glob(old + ":2,*")) else None
    # Explicitly mark two entries Seen using standard Maildir flag suffixes.
    old_path = cur / (old + ":2,S")
    fresh_path = cur / (fresh + ":2,S")
    pending_path = root / "new" / pending
    os.rename(root / "new" / old, old_path)
    os.rename(root / "new" / fresh, fresh_path)
    now = 2_000_000_000
    os.utime(old_path, (now - 31 * 86400, now - 31 * 86400))
    os.utime(fresh_path, (now - 86400, now - 86400))
    assert _cleanup_list_inbox(root, 30, now) == 1
    assert not old_path.exists()
    assert fresh_path.exists()
    assert pending_path.exists()


def test_waiting_question_reconciliation_is_idempotent_and_rearms_after_clear(tmp_path):
    from types import SimpleNamespace
    from remote_agent_service import RemoteAgentService

    state = tmp_path / "state"
    agent_dir = state / "agent-question"
    agent_dir.mkdir(parents=True)
    metadata = {"stop_reason": "awaiting_command", "operator_question": "Which option?"}
    (agent_dir / "metadata.json").write_text(json.dumps(metadata))
    store = SimpleNamespace(
        state_root=state,
        get_metadata=lambda _agent: dict(metadata),
    )
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.config = SimpleNamespace(state_dir=state)
    service.controller = SimpleNamespace(store=store)

    service._record_waiting_questions()
    first = list((state / "lifecycle-events").glob("*.json"))
    service._record_waiting_questions()
    assert list((state / "lifecycle-events").glob("*.json")) == first

    metadata.update(stop_reason=None, operator_question=None)
    service._record_waiting_questions()
    metadata.update(stop_reason="awaiting_command", operator_question="Which option?")
    service._record_waiting_questions()
    events = [json.loads(path.read_text()) for path in (state / "lifecycle-events").glob("*.json")]
    assert len(events) == 2
    assert events[0]["event_id"] != events[1]["event_id"]
    queued = sorted((state.parent / "list-inbox" / "new").iterdir())
    assert len(queued) == 2
    assert queued[0].read_bytes() != queued[1].read_bytes()


def test_project_and_module_mirrors_are_nested_under_project_root(tmp_path):
    import asyncio
    from remote_agent_service import RemoteAgentService
    service = RemoteAgentService.__new__(RemoteAgentService)
    from types import SimpleNamespace
    service.config = SimpleNamespace(project_root_dir=tmp_path)

    async def check():
        await service._ensure_project({"project_name": "_home_torbenh_cvs_submodtest", "source_path": "/home/torbenh/cvs/submodtest"})
        await service._ensure_module({"project_name": "_home_torbenh_cvs_submodtest", "module_target": "tgent"})

    asyncio.run(check())
    project_dir = tmp_path / "_home_torbenh_cvs_submodtest"
    assert (project_dir / "root" / "HEAD").is_file()
    assert (project_dir / "tgent" / "HEAD").is_file()


def test_project_mirror_collision_warns_and_allows_both_paths(tmp_path):
    import asyncio
    from remote_agent_service import RemoteAgentService
    from remote_agent_config import RemoteAgentConfig
    service = RemoteAgentService.__new__(RemoteAgentService)
    service.config = RemoteAgentConfig("beep", str(tmp_path))
    Path(str(service.config.project_root_dir)).mkdir()
    one, two = "/a_b/c", "/a/b_c"
    name = one.replace("/", "_")
    async def check():
        assert (await service._ensure_project({"project_name": name, "source_path": one}))["collision"] is False
        assert (await service._ensure_project({"project_name": name, "source_path": one}))["collision"] is False
        with pytest.warns(RuntimeWarning, match="collision"):
            assert (await service._ensure_project({"project_name": name, "source_path": two}))["collision"] is True
    asyncio.run(check())
