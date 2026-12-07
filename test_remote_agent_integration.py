"""Local integration coverage for remote upload and snapshot publication."""

from __future__ import annotations

import asyncio
import email.message
import mailbox
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

import remote_agent_adapter as adapter_module
import mcp_agent
import mcp_tgit_review
from agent_sandbox import RuntimeManifest, RuntimeMount, SandboxRuntimeLayout, write_runtime_manifest
from agent_snapshot import SnapshotError, create_project_snapshot
from remote_agent_adapter import RemoteAgentAdapter
from remote_agent_config import RemoteAgentConfig
from remote_agent_daemon import build_operation_handlers, serve_stdio
from remote_agent_protocol import dispatch_request
from remote_agent_upload import RemoteUploadManager


def test_local_submit_patch_calls_synchronous_publisher(monkeypatch, tmp_path):
    snapshot = SimpleNamespace(project_root=tmp_path / "snapshot")
    snapshot.project_root.mkdir()
    monkeypatch.setattr(mcp_agent, "_STATE_ROOT", tmp_path / "state")
    monkeypatch.setattr(mcp_agent, "_controller", lambda: SimpleNamespace(store=SimpleNamespace(
        get_metadata=lambda agent_id: {
            "snapshot_project": str(snapshot.project_root),
            "project_mirror": str(tmp_path / "mirror"),
            "work_repository": str(tmp_path / "work"),
        }
    )))
    expected = {"submission": "published"}
    calls = []

    def publish(params, *, state_dir, project_root_dir):
        calls.append((params, state_dir, project_root_dir))
        return expected

    import remote_agent_service
    monkeypatch.setattr(remote_agent_service, "publish_submission", publish)

    result = asyncio.run(mcp_agent._submit_patch(snapshot, {"agent_id": "agent"}))

    assert result is expected
    assert calls[0][0]["_project_mirror"] == str(tmp_path / "mirror")


def _git(project: Path, *arguments: str) -> None:
    subprocess.run(
        ("git", "-C", str(project), *arguments),
        check=True,
        capture_output=True,
        text=True,
    )


def _project(root: Path, content: str) -> Path:
    root.mkdir()
    subprocess.run(("git", "-C", str(root), "init", "-q"), check=True)
    _git(root, "config", "user.name", "Integration Test")
    _git(root, "config", "user.email", "integration@example.invalid")
    (root / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "tracked.txt")
    _git(root, "commit", "-m", "initial")
    # Include uncommitted local state in the transfer, as the adapter does.
    (root / "tracked.txt").write_text(content, encoding="utf-8")
    (root / "local-change.txt").write_text(content, encoding="utf-8")
    return root


def _transfer(manager: RemoteUploadManager, upload_id: str, project: Path) -> None:
    incoming = manager.incoming_path(upload_id)
    assert incoming.is_dir()
    shutil.copytree(project, incoming, dirs_exist_ok=True)
    manager.finalize_upload_handler()({"upload_id": upload_id})


def _snapshot_or_skip(checkout: Path, destination: Path):
    try:
        return create_project_snapshot(checkout, destination)
    except SnapshotError as err:
        if "reflink" in str(err).lower() or "operation not supported" in str(err).lower():
            pytest.skip(f"Filesystem does not support snapshot copies: {err}")
        raise

def _write_test_runtime(config: RemoteAgentConfig, version: str) -> None:
    from datetime import datetime, timezone

    from agent_sandbox import RuntimeManifest, RuntimeMount, SandboxRuntimeLayout, write_runtime_manifest

    version_root = Path(str(config.runtime_dir / "versions" / version))
    python_mount = version_root / "mounts" / "mount-000"
    (python_mount / "bin").mkdir(parents=True)
    (python_mount / "bin" / "python").write_text("test python", encoding="utf-8")
    (python_mount / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    write_runtime_manifest(
        version_root / "manifest.json",
        RuntimeManifest(
            version=version,
            rsync_completed_at=datetime.now(timezone.utc),
            layout=SandboxRuntimeLayout(
                (
                    RuntimeMount(Path("/usr"), Path("/usr")),
                    RuntimeMount(python_mount, Path("/opt/runtime-python")),
                )
            ),
        ),
    )


def test_protocol_uploads_create_isolated_snapshots_concurrently(tmp_path: Path) -> None:
    """The real protocol, upload manager, and Git snapshot code preserve each upload."""
    uploads = RemoteUploadManager(tmp_path / "uploads")
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    projects = {
        "upload-one": _project(tmp_path / "project-one", "first upload\n"),
        "upload-two": _project(tmp_path / "project-two", "second upload\n"),
    }

    def start_agent(checkout: Path, request: dict[str, object]) -> dict[str, str]:
        agent_id = str(request["agent_id"])
        snapshot = _snapshot_or_skip(checkout, snapshots / agent_id)
        return {"agent_id": agent_id, "snapshot": str(snapshot.project_root)}

    handlers = build_operation_handlers(
        uploads,
        start_agent=start_agent,
        lifecycle_handlers={},
    )

    for upload_id, project in projects.items():
        prepared = dispatch_request(
            {
                "schema_version": 1,
                "operation": "prepare_upload",
                "request_id": f"prepare-{upload_id}",
                "upload_id": upload_id,
            },
            handlers,
        )
        assert prepared["ok"] is True
        _transfer(uploads, upload_id, project)

    gate = threading.Barrier(2)

    def start(upload_id: str) -> dict[str, object]:
        gate.wait(timeout=5)
        return dispatch_request(
            {
                "schema_version": 1,
                "operation": "start",
                "request_id": f"start-{upload_id}",
                "upload_id": upload_id,
                "request": {"agent_id": upload_id},
            },
            handlers,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(start, projects))

    assert all(response["ok"] is True for response in responses)
    assert not any((uploads.completed / upload_id).exists() for upload_id in projects)
    for upload_id, expected in (
        ("upload-one", "first upload\n"),
        ("upload-two", "second upload\n"),
    ):
        snapshot_project = snapshots / upload_id / "project"
        assert (snapshot_project / "tracked.txt").read_text(encoding="utf-8") == expected
        assert (snapshot_project / "local-change.txt").read_text(encoding="utf-8") == expected

    # Changes to a later source checkout cannot affect an already published snapshot.
    (projects["upload-one"] / "tracked.txt").write_text("changed later\n", encoding="utf-8")
    assert (snapshots / "upload-one" / "project" / "tracked.txt").read_text(encoding="utf-8") == "first upload\n"


def test_interrupted_upload_cannot_start_and_is_reaped_by_cleanup(tmp_path: Path) -> None:
    uploads = RemoteUploadManager(tmp_path / "uploads")
    handlers = build_operation_handlers(
        uploads,
        start_agent=lambda _checkout, _request: pytest.fail("incomplete upload reached controller"),
        lifecycle_handlers={},
    )
    dispatch_request(
        {
            "schema_version": 1,
            "operation": "prepare_upload",
            "request_id": "prepare-interrupted",
            "upload_id": "interrupted",
        },
        handlers,
    )
    partial = uploads.incoming / "interrupted"
    (partial / "partial-file").write_text("partial transfer", encoding="utf-8")

    output = io.StringIO()
    result = serve_stdio(
        handlers,
        stdin=io.StringIO(json.dumps({
            "schema_version": 1,
            "operation": "start",
            "request_id": "start-interrupted",
            "upload_id": "interrupted",
            "request": {"agent_id": "agent-interrupted"},
        }) + chr(10)),
        stdout=output,
    )

    response = json.loads(output.getvalue())
    assert result == 0
    assert response["ok"] is False
    assert partial.is_dir()
    os.utime(partial, (100.0, 100.0))
    assert uploads.cleanup_abandoned(older_than_seconds=60, now=200.0) == ("interrupted",)
    assert not partial.exists()


def test_remote_service_lifecycle_pins_runtime_version(tmp_path: Path, monkeypatch, request) -> None:
    """Exercise service start/status/logs/stop/reap using only local resources."""
    from pathlib import PurePosixPath

    from remote_agent_config import RemoteAgentConfig
    from remote_agent_service import RemoteAgentService

    remote_base = Path(tempfile.mkdtemp(prefix="tgent-", dir="/tmp"))
    request.addfinalizer(lambda: shutil.rmtree(remote_base, ignore_errors=True))
    config = RemoteAgentConfig("local-test", PurePosixPath(str(remote_base)))
    _write_test_runtime(config, "runtime-1")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_bwrap = fake_bin / "bwrap"
    fake_bwrap.write_text(
        "#!/bin/sh\necho fake worker stderr >&2\nexec sleep 300\n",
        encoding="utf-8",
    )
    fake_bwrap.chmod(0o700)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "Integration Test")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "user.email")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "integration@example.invalid")

    project = _project(tmp_path / "source", "uploaded project\n")
    _git(project, "branch", "feature/test")
    _git(project, "tag", "v-test")
    _git(project, "update-ref", "refs/custom/test", "HEAD")
    (project / "deleted.txt").write_text("committed\n")
    _git(project, "add", "deleted.txt")
    _git(project, "commit", "-m", "add deleted file")
    (project / "deleted.txt").unlink()
    (project / ".venv").mkdir()
    (project / ".venv" / "marker").write_text("venv")
    model_config = tmp_path / "model.toml"
    model_config.write_text('[settings]\nbase_url="http://localhost"\napi_key="test"\nmodel="test"\n')
    monkeypatch.setenv("TGIT_AGENT_LLM_CONFIG", str(model_config))
    service = RemoteAgentService(config)
    assert service.controller.worker_command == (
        "/opt/runtime-python/bin/python", "-m", "agent_worker"
    )
    startup_errors: list[Exception] = []
    original_start_agent = service.controller.start_agent

    async def record_start_error(*args, **kwargs):
        try:
            return await original_start_agent(*args, **kwargs)
        except Exception as err:
            startup_errors.append(err)
            raise

    service.controller.start_agent = record_start_error

    async def exercise_lifecycle() -> None:
        try:
            prepared = await service._dispatch({
                "schema_version": 1,
                "operation": "prepare_upload",
                "request_id": "prepare-lifecycle",
                "upload_id": "lifecycle-upload",
            })
            assert prepared["ok"] is True
            uploaded_checkout = service.uploads.incoming / "lifecycle-upload"
            shutil.copytree(project, uploaded_checkout, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))
            name = str(project).replace("/", "_")
            await service._ensure_project({"project_name": name, "source_path": str(project)})
            base = subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"], text=True).strip()
            _git(project, "push", str(config.project_root_dir / name / "root"), "+refs/*:refs/*", f"{base}:refs/agent-sync/{base}")
            finalized = await service._dispatch({
                "schema_version": 1,
                "operation": "finalize_upload",
                "request_id": "finalize-lifecycle",
                "upload_id": "lifecycle-upload",
            })
            assert finalized["ok"] is True

            started = await service._dispatch({
                "schema_version": 1,
                "operation": "start",
                "request_id": "start-lifecycle",
                "upload_id": "lifecycle-upload",
                "request": {"schema_version": 1, "task": "run lifecycle test", "_project_name": name, "_base_commit": base},
            })
            assert started["ok"] is True, (started, startup_errors)
            agent_id = started["result"]["agent_id"]

            # A later runtime publication must not change the service's selected
            # runtime or the version recorded for this agent.
            _write_test_runtime(config, "runtime-2")
            status = await service._dispatch({
                "schema_version": 1,
                "operation": "status",
                "request_id": "status-lifecycle",
                "agent_id": agent_id,
            })
            assert status["ok"] is True
            assert status["result"]["runtime_version"] == "runtime-1"
            snapshot = Path(status["result"]["snapshot_project"])
            mirror = Path(str(config.project_root_dir / name / "root"))
            assert (snapshot / ".git/objects/info/alternates").read_text().strip() == str(mirror / "objects")
            assert subprocess.check_output(["git", "-C", str(snapshot), "rev-parse", "HEAD"], text=True).strip() == base
            for ref in ("refs/heads/feature/test", "refs/tags/v-test", "refs/custom/test"):
                expected = subprocess.check_output(["git", "--git-dir", str(mirror), "rev-parse", ref], text=True).strip()
                actual = subprocess.check_output(["git", "-C", str(snapshot), "rev-parse", ref], text=True).strip()
                assert actual == expected
            source = str(project).replace("/", "_")
            assert subprocess.check_output(["git", "-C", str(snapshot), "config", "--get", "remote.origin.url"], text=True).strip() == str(mirror)
            assert (snapshot / "tracked.txt").read_text() == "uploaded project\n"
            assert (snapshot / "local-change.txt").read_text() == "uploaded project\n"
            assert not (snapshot / "deleted.txt").exists()
            assert (snapshot / ".venv" / "marker").read_text() == "venv"

            log_path = Path(service.controller.store.get_metadata(agent_id)["worker_log"])
            for _ in range(100):
                if log_path.exists() and log_path.stat().st_size:
                    break
                await asyncio.sleep(0.01)

            logs = await service._dispatch({
                "schema_version": 1,
                "operation": "logs",
                "request_id": "logs-lifecycle",
                "agent_id": agent_id,
                "max_bytes": 1024,
            })
            assert logs["ok"] is True
            assert "fake worker stderr" in logs["result"]["log"]

            stopped = await service._dispatch({
                "schema_version": 1,
                "operation": "stop",
                "request_id": "stop-lifecycle",
                "agent_id": agent_id,
            })
            assert stopped["ok"] is True
            assert stopped["result"]["state"] == "stopped"

            # Source changes are published independently; continuation keeps
            # the existing agent snapshot without overlaying source files.
            _git(project, "add", "-A")
            _git(project, "commit", "-m", "advance source")
            (project / "tracked.txt").write_text("new working tree\n")
            (project / "local-change.txt").unlink()
            _git(project, "push", str(mirror), "HEAD:refs/heads/moving")
            _git(project, "push", str(mirror), "+refs/*:refs/*", f"{base}:refs/agent-sync/{base}")
            continued = await service._dispatch({"schema_version": 1, "operation": "continue", "request_id": "continue", "agent_id": agent_id, "messages": [{"role": "user", "content": "continue"}]})
            assert continued["ok"], continued
            child = continued["result"]["agent_id"]
            child_metadata = service.controller.store.get_metadata(child)
            child_snapshot = Path(child_metadata["snapshot_project"])
            assert child_metadata["base_commit"] == base
            assert child_metadata["project_mirror"] == str(mirror)
            assert subprocess.check_output(["git", "-C", str(child_snapshot), "rev-parse", "HEAD"], text=True).strip() == base
            assert (child_snapshot / "tracked.txt").read_text() == "uploaded project\n"
            assert (child_snapshot / "local-change.txt").read_text() == "uploaded project\n"
            assert (child_snapshot / ".git/objects/info/alternates").read_text().strip() == str(mirror / "objects")
            await service.controller.stop_agent(child)
            reaped = await service._dispatch({
                "schema_version": 1,
                "operation": "reap",
                "request_id": "reap-lifecycle",
                "agent_id": agent_id,
            })
            assert reaped["ok"] is True
            assert reaped["result"]["state"] == "reaped"
        finally:
            await service.controller.shutdown()

    asyncio.run(exercise_lifecycle())


def test_mail_pump_queues_and_mcp_fetch_only_drains(tmp_path, monkeypatch):
    import json
    calls = []
    async def delivered():
        calls.append("remote")
        return {"status": "ok", "submissions": [{"agent_id": "a"}], "events": []}
    monkeypatch.setattr(mcp_agent, "_fetch_pending_agent_mail", delivered)
    monkeypatch.setattr(mcp_agent, "_MAIL_QUEUE_PATH", tmp_path / "queue.json")
    monkeypatch.setattr(mcp_agent, "_MAIL_PUMP_LOCK", asyncio.Lock())
    pumped = asyncio.run(mcp_agent._pump_remote_agent_mail())
    assert pumped["submissions"] == [{"agent_id": "a"}]
    assert json.loads((tmp_path / "queue.json").read_text()) == [pumped]
    drained = asyncio.run(mcp_agent.fetch_pending_agent_mail())
    assert drained["submissions"] == [{"agent_id": "a"}]
    assert calls == ["remote"]
    assert asyncio.run(mcp_agent.fetch_pending_agent_mail()) == {
        "status": "ok", "submissions": [], "events": []}


def test_mail_pump_retains_errors_for_retry_and_drain(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_agent, "_MAIL_QUEUE_PATH", tmp_path / "queue.json")
    monkeypatch.setattr(mcp_agent, "_MAIL_PUMP_LOCK", asyncio.Lock())
    async def failed():
        return {"status": "error", "message": "offline", "agents": []}
    monkeypatch.setattr(mcp_agent, "_fetch_pending_agent_mail", failed)
    asyncio.run(mcp_agent._pump_remote_agent_mail())
    assert asyncio.run(mcp_agent.fetch_pending_agent_mail()) == {
        "status": "partial", "submissions": [], "events": []}


def test_virtual_list_maildir_delivery_is_idempotent_and_preserves_identity(tmp_path):
    paths = mcp_tgit_review.ReviewPaths(
        state_root=tmp_path / "state", series_root=tmp_path / "state/series",
        mail_spool=tmp_path / "incoming", list_inbox=tmp_path / "list-inbox",
    )
    message = email.message.EmailMessage()
    message["Message-ID"] = "<same@example.test>"
    message["In-Reply-To"] = "<parent@example.test>"
    message["References"] = "<root@example.test> <parent@example.test>"
    message["Subject"] = "Patch"
    message.set_content("body")
    mcp_tgit_review._deliver_messages_to_maildirs([message], paths)
    mcp_tgit_review._deliver_messages_to_maildirs([message], paths)
    for destination in (paths.list_inbox, paths.mail_spool):
        box = mailbox.Maildir(destination, create=False)
        try:
            stored = list(box)
            assert len(stored) == 1
            assert stored[0]["Message-ID"] == message["Message-ID"]
            assert stored[0]["In-Reply-To"] == message["In-Reply-To"]
            assert stored[0]["References"] == message["References"]
            assert stored[0].get_payload() == message.get_payload()
        finally:
            box.close()


def test_virtual_list_delivery_requires_message_id_and_reports_failure(tmp_path):
    paths = mcp_tgit_review.ReviewPaths(tmp_path, tmp_path / "series", tmp_path / "incoming", tmp_path / "list")
    with pytest.raises(ValueError, match="Message-ID"):
        mcp_tgit_review._deliver_messages_to_maildirs([email.message.EmailMessage()], paths)


def test_remote_submission_fetch_is_versioned_idempotent_and_not_redelivered(tmp_path, monkeypatch):
    # Exercise local API semantics with a synthetic, valid-looking mbox; isolate
    # all importer state and replace validation (covered separately) only here.
    paths = mcp_tgit_review.ReviewPaths(
        state_root=tmp_path / "review-state", series_root=tmp_path / "review-state/series",
        mail_spool=tmp_path / "maildir",
        list_inbox=tmp_path / "list-inbox",
    )
    monkeypatch.setattr(mcp_tgit_review, "DEFAULT_PATHS", paths)
    calls = []
    mail_deliveries = []
    monkeypatch.setattr(mcp_tgit_review, "_deliver_messages_to_maildirs", lambda messages, paths: mail_deliveries.append(messages))
    def fake_import(raw, **kwargs):
        calls.append(kwargs)
        return {"status": "ok", "series_id": kwargs["series_id"], "revision": 1,
                "idempotent": len(calls) > 1}
    monkeypatch.setattr(mcp_tgit_review, "import_patch_series", fake_import)
    class Remote:
        def __init__(self): self.version = 1
        def fetch_pending_agent_mail(self):
            return {"submissions": [{"agent_id": "agent-x", "version": self.version,
                "mbox": "From nobody\nMessage-ID: <p{}@example>\n\nPatch\n".format(self.version),
                "base_commit": "base", "submitted_head": "head"}], "events": []}
    remote = Remote()
    monkeypatch.setattr(mcp_agent, "_remote_adapter", lambda: remote)
    monkeypatch.setattr(mcp_agent, "_PROJECT_ROOT", tmp_path)
    first = asyncio.run(mcp_agent._fetch_pending_agent_mail())
    repeat = asyncio.run(mcp_agent._fetch_pending_agent_mail())
    assert len(calls) == 2 and calls[1]["redeliver_existing"] is False
    assert first["submissions"][0]["series_id"] == "remote-agent-x-v1"
    # The imported patch series itself is the notification; no extra halted-agent notice.
    assert mail_deliveries == []
    assert calls[0]["series_id"] == "remote-agent-x-v1" and calls[0]["submission_version"] == 1
    assert repeat["submissions"][0].get("maildir_delivered") is None
    remote.version = 2
    second_version = asyncio.run(mcp_agent._fetch_pending_agent_mail())
    assert second_version["submissions"][0]["series_id"] == "remote-agent-x-v2"
    assert calls[-1]["series_id"] == "remote-agent-x-v2"
