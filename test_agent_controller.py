"""Tests for agent controller request validation and state boundaries."""

from __future__ import annotations

import pytest
from pathlib import Path
from importlib.metadata import EntryPoint, EntryPoints
from unittest.mock import patch

from agent_controller import AgentController, AgentControllerError
from agent_store import AgentStore


@pytest.mark.anyio
async def test_halt_state_notifies_once_after_persisted_while_worker_alive(tmp_path) -> None:
    from types import SimpleNamespace

    agent_id = "halt-agent"
    store = AgentStore(tmp_path / "state")
    store.create(agent_id, {"agent_id": agent_id, "state": "running"}, [])
    controller = AgentController.__new__(AgentController)
    controller.store = store
    runtime = SimpleNamespace(halt_notified=False)
    controller._runtimes = {agent_id: runtime}
    observed = []
    def callback(callback_id, metadata):
        observed.append((callback_id, metadata["state"], store.get_metadata(callback_id)["state"]))
    controller.lifecycle_callback = callback

    await controller._update_state(agent_id, {"state": "halted"})
    await controller._update_state(agent_id, {"state": "halted"})
    assert observed == [(agent_id, "halted", "halted")]
    assert runtime.halt_notified is True


@pytest.mark.anyio
async def test_submit_patch_rejects_base_as_head_before_git_or_callback() -> None:
    from types import SimpleNamespace

    base = "a" * 40
    controller = AgentController.__new__(AgentController)
    controller.patch_submit_callback = lambda *_args: pytest.fail("must not publish")
    controller._runtimes = {"agent": SimpleNamespace(snapshot=SimpleNamespace(base_commit=base))}
    class Store:
        def update_metadata(self, *_args):
            pytest.fail("must not update metadata")
    controller.store = Store()
    with pytest.raises(AgentControllerError, match="no committed changes to submit.*Make and commit.*private agent repository.*does not modify the operator checkout"):
        await controller._submit_patch("agent", {"base_commit": base, "head_commit": base})


def test_resolve_agent_id_prefix_validation_and_canonical_full_id(tmp_path) -> None:
    store = AgentStore(tmp_path / "state")
    for agent_id in ("abcdef001122", "abcdef991122"):
        store.create(agent_id, {"agent_id": agent_id, "state": "halted"}, [])
    controller = AgentController.__new__(AgentController)
    controller.store = store

    assert controller.resolve_agent_id("abcdef001122") == "abcdef001122"
    with pytest.raises(AgentControllerError, match="Ambiguous"):
        controller.resolve_agent_id("abcdef")
    with pytest.raises(AgentControllerError, match="Unknown"):
        controller.resolve_agent_id("deadbeef")
    with pytest.raises(Exception, match="Invalid agent_id"):
        controller.resolve_agent_id("abc!")


@pytest.mark.anyio
async def test_status_history_and_stop_resolve_unique_prefix(tmp_path) -> None:
    agent_id = "1234abcd5678"
    store = AgentStore(tmp_path / "state")
    store.create(agent_id, {"agent_id": agent_id, "state": "halted"}, [{"role": "user", "content": "x"}])
    controller = AgentController.__new__(AgentController)
    controller.store = store
    controller._runtimes = {}

    assert (await controller.get_status("1234"))["agent_id"] == agent_id
    assert await controller.get_history("1234") == [{"role": "user", "content": "x"}]
    with pytest.raises(AgentControllerError, match="Ambiguous|Unknown"):
        await controller.stop_agent("ffff")


@pytest.mark.anyio
async def test_agent_mail_send_authorization_routing_and_idempotency(tmp_path):
    controller = AgentController.__new__(AgentController)
    controller.mail_lists = {"dev": {"agents": ["worker-a"]}}
    controller.main_agent_id = "main"
    controller.main_agent_destination = "main@local"
    controller.list_inbox_path = tmp_path / "lists"
    class Store:
        state_root = tmp_path / "state"
    controller.store = Store()
    mailbox_path = tmp_path / "state" / "mailboxes" / "main"
    (mailbox_path / "new").mkdir(parents=True)
    (mailbox_path / "cur").mkdir()
    (mailbox_path / "tmp").mkdir()
    controller._agent_mailbox = lambda _agent: mailbox_path
    result = await controller._mail_send("worker-a", {"destination":"dev", "subject":"Hi", "body":"body", "to":"other@local", "cc":"cc@local"})
    assert result["duplicate"] is False
    again = await controller._mail_send("worker-a", {"destination":"dev", "subject":"Hi", "body":"body", "to":"other@local"})
    assert again["duplicate"] is True
    assert len(list((tmp_path / "lists" / "new").iterdir())) == 1
    with pytest.raises(AgentControllerError, match="not authorized"):
        await controller._mail_send("worker-b", {"destination":"dev", "subject":"x", "body":"x", "to":"main@local"})
    own_result = await controller._mail_send("main", {"destination":"main@local", "subject":"x", "body":"x"})
    assert own_result["destination"] == "main@local"
    assert len(list((mailbox_path / "new").iterdir())) == 1


@pytest.mark.anyio
async def test_start_rejects_unsupported_history_role() -> None:
    with pytest.raises(AgentControllerError, match="unsupported role 'operator'"):
        AgentController._validate_start_request({"schema_version": 1, "history": [{"role": "operator", "content": "x"}]})


@pytest.mark.anyio
async def test_model_complete_rejects_role_before_callback() -> None:
    controller = AgentController.__new__(AgentController)
    controller.model_callback = lambda *_args: pytest.fail("model callback must not run")
    with pytest.raises(AgentControllerError, match="unsupported role 'operator'"):
        await controller._model_complete("agent", {"messages": [{"role": "operator", "content": "x"}]})


def test_start_request_seeds_copilotchat_user_message() -> None:
    history, max_calls, max_runtime = AgentController._validate_start_request(
        {
            "schema_version": 1,
            "task": "Fix the failing test.",
        }
    )

    assert history[0]["role"] == "user"
    assert history[0]["content"] == "Fix the failing test."
    assert isinstance(history[0]["id"], str)
    assert max_calls == 200
    assert max_runtime == 43200
    assert AgentController._validate_start_request({"schema_version": 1, "task": "x"})[0]


def test_start_request_model_configuration_validation_and_overrides() -> None:
    assert AgentController._validate_start_request({
        "schema_version": 1, "task": "x", "model": "custom-model", "reasoning_effort": "high"
    })[0]
    for invalid in ({"model": " "}, {"model": 7}, {"reasoning_effort": "extreme"}, {"reasoning_effort": None}):
        with pytest.raises(AgentControllerError, match="model|reasoning_effort"):
            AgentController._validate_start_request({"schema_version": 1, "task": "x", **invalid})


def test_start_request_preserves_supplied_history_and_fields() -> None:
    transcript = [{"role": "assistant", "content": "answer", "id": "m1", "model": "test"}]

    history, max_calls, max_runtime = AgentController._validate_start_request(
        {
            "schema_version": 1,
            "history": transcript,
            "limits": {"max_model_calls": 7, "max_runtime_seconds": 90},
        }
    )

    assert history == transcript
    assert history[0] is transcript[0]
    assert max_calls == 7
    assert max_runtime == 90


def test_start_request_appends_task_after_existing_history() -> None:
    transcript = [{"role": "user", "content": "initial", "id": "u1"}]

    history, _calls, _runtime = AgentController._validate_start_request(
        {"schema_version": 1, "history": transcript, "task": "follow-up"}
    )

    assert history[0] is transcript[0]
    assert history[1]["content"] == "follow-up"


@pytest.mark.parametrize(
    "start_request, message",
    [
        ([], "object"),
        ({"schema_version": 2, "task": "task"}, "schema_version"),
        ({"schema_version": 1}, "Provide task"),
        ({"schema_version": 1, "task": " "}, "non-empty"),
        ({"schema_version": 1, "task": "task", "project": "/tmp"}, "Unknown"),
        ({"schema_version": 1, "task": "task", "limits": {"network": True}}, "limits"),
        ({"schema_version": 1, "task": "task", "limits": {"max_model_calls": 0}}, "positive integers"),
    ],
)
def test_rejects_invalid_start_requests(start_request: object, message: str) -> None:
    with pytest.raises(AgentControllerError, match=message):
        AgentController._validate_start_request(start_request)


@pytest.mark.anyio
async def test_agent_tool_allowlist_is_operator_set_and_worker_read_only(tmp_path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "mcp_example.py").write_text("mcp = object()\n", encoding="utf-8")

    class Store:
        def get_metadata(self, _agent_id):
            return {"state": "running", "snapshot_project": str(project)}

    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    controller._tool_allowlists = {}
    controller._runtimes = {
        "agent": type("Runtime", (), {"process": type("Process", (), {"returncode": None})()})()
    }

    entry_points = [EntryPoint(name="mcp_example", value="mcp_example:mcp", group="tgit_agent.mcp_servers")]
    with patch("agent_controller.importlib.metadata.entry_points", return_value=EntryPoints(entry_points)):
        assert await controller._get_tool_allowlist("agent", {}) == {"tools": []}
        assert await controller.set_agent_tools("agent", ["mcp_example"]) == {
            "agent_id": "agent", "tools": ["mcp_example"]
        }
        assert await controller._get_tool_allowlist("agent", {}) == {"tools": ["mcp_example"]}
        for tools in (["mcp_agent"], ["mcp_missing"], ["../mcp_example"], ["mcp_example", "mcp_example"]):
            with pytest.raises(AgentControllerError):
                await controller.set_agent_tools("agent", tools)


@pytest.mark.anyio
async def test_stop_inactive_awaiting_review_agent_makes_it_terminal() -> None:
    class Store:
        metadata = {"agent_id": "agent", "state": "awaiting_review"}

        def get_metadata(self, _agent_id):
            return dict(self.metadata)

        def update_metadata(self, _agent_id, values):
            self.metadata.update(values)
            return dict(self.metadata)

    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    controller._runtimes = {}

    result = await controller.stop_agent("agent")

    assert result["state"] == "stopped"
    assert result["stop_reason"] == "operator_stopped"


@pytest.mark.anyio
async def test_stop_live_submitted_worker_then_acknowledge_is_idempotent() -> None:
    class Store:
        metadata = {"agent_id": "agent", "state": "awaiting_review", "submitted_head": "a" * 40}
        def get_metadata(self, _agent_id): return dict(self.metadata)
        def update_metadata(self, _agent_id, values):
            self.metadata.update(values)
            return dict(self.metadata)

    store = Store()
    class Process:
        returncode = None
        def terminate(self): self.returncode = -15
        async def wait(self): return self.returncode

    class IPC:
        async def close_worker(self): pass

    class Runtime:
        def __init__(self):
            self.process = Process()
            self.ipc = IPC()
            self.stop_requested = False
            self.monitor = asyncio.create_task(self._monitor())
        async def _monitor(self):
            await self.process.wait()
            if store.metadata["state"] not in {"stopped", "failed", "reaped"}:
                store.update_metadata("agent", {"state": "stopped", "exit_code": self.process.returncode})

    import asyncio
    runtime = Runtime()
    controller = AgentController.__new__(AgentController)
    controller.store = store
    controller._runtimes = {"agent": runtime}
    controller.resolve_agent_id = lambda agent_id: agent_id

    stopped = await controller.stop_agent("agent")
    assert stopped["state"] == "stopped"
    assert stopped["submitted_head"] == "a" * 40
    acknowledged = await controller.acknowledge_submitted_patch_applied("agent")
    again = await controller.acknowledge_submitted_patch_applied("agent")
    assert acknowledged["patch_applied_acknowledgement"]["submitted_head"] == "a" * 40
    assert again["patch_applied_acknowledgement"] == acknowledged["patch_applied_acknowledgement"]


@pytest.mark.anyio
async def test_reap_rejects_awaiting_review_and_preserves_submitted_artifact(tmp_path) -> None:
    class Store:
        def __init__(self):
            self.metadata = {"agent_id": "agent", "state": "awaiting_review",
                            "snapshot_root": str(snapshot), "submitted_head": "abc"}
            self.removed = False

        def get_metadata(self, _agent_id):
            return dict(self.metadata)

        def remove(self, _agent_id):
            self.removed = True

    snapshot = tmp_path / "snapshots" / "agent"
    snapshot.mkdir(parents=True)
    artifact = tmp_path / "patches" / "agent.patch"
    artifact.parent.mkdir()
    artifact.write_text("submitted", encoding="utf-8")
    store = Store()
    controller = AgentController.__new__(AgentController)
    controller.store = store
    controller.snapshot_root = tmp_path / "snapshots"
    controller._runtimes = {}
    with patch("agent_controller.remove_project_snapshot") as remove_snapshot:
        result = await controller.reap_agents(["agent"])
    assert result["results"][0]["status"] == "excluded"
    remove_snapshot.assert_not_called()
    assert not store.removed
    assert artifact.read_text(encoding="utf-8") == "submitted"


@pytest.mark.anyio
async def test_acknowledge_applied_patch_is_auditable_idempotent_and_allows_reap(tmp_path) -> None:
    snapshot = tmp_path / "snapshots" / "agent"

    class Store:
        metadata = {"agent_id": "agent", "state": "awaiting_review", "submitted_head": "abc", "snapshot_root": str(snapshot)}
        def get_metadata(self, _agent_id):
            return dict(self.metadata)
        def update_metadata(self, _agent_id, values):
            self.metadata.update(values)
            return dict(self.metadata)
        def remove(self, _agent_id):
            self.removed = True
    snapshot.mkdir(parents=True)
    artifact = tmp_path / "review.patch"
    artifact.write_text("review artifact", encoding="utf-8")
    store = Store()
    controller = AgentController.__new__(AgentController)
    controller.store = store
    controller.snapshot_root = tmp_path / "snapshots"
    controller._runtimes = {}
    first = await controller.acknowledge_submitted_patch_applied("agent")
    second = await controller.acknowledge_submitted_patch_applied("agent")
    assert first["patch_applied_acknowledgement"]["submitted_head"] == "abc"
    assert second["patch_applied_acknowledgement"] == first["patch_applied_acknowledgement"]
    assert store.metadata["submitted_head"] == "abc"
    await controller.stop_agent("agent")
    store.metadata["state"] = "stopped"
    with patch("agent_controller.remove_project_snapshot"): 
        result = (await controller.reap_agents(["agent"]))["results"][0]
    assert result["state"] == "reaped"
    assert artifact.read_text(encoding="utf-8") == "review artifact"


@pytest.mark.anyio
async def test_acknowledge_patch_rejects_missing_patch_and_active_state() -> None:
    class Store:
        metadata = {"agent_id": "agent", "state": "running"}
        def get_metadata(self, _agent_id):
            return dict(self.metadata)
        def update_metadata(self, _agent_id, values):
            self.metadata.update(values)
            return dict(self.metadata)

    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    controller._runtimes = {}
    with pytest.raises(AgentControllerError, match="no submitted patch"):
        await controller.acknowledge_submitted_patch_applied("agent")
    controller.store.metadata.update(state="running", submitted_head="abc")
    with pytest.raises(AgentControllerError, match="must be inactive"):
        await controller.acknowledge_submitted_patch_applied("agent")


@pytest.mark.anyio
async def test_nack_patch_records_reason_idempotently_and_allows_reap(tmp_path) -> None:
    snapshot = tmp_path / "snapshots" / "agent"
    snapshot.mkdir(parents=True)
    artifact = tmp_path / "retained.patch"
    artifact.write_text("submitted artifact", encoding="utf-8")
    class Store:
        metadata = {"agent_id": "agent", "state": "stopped", "submitted_head": "abc", "snapshot_root": str(snapshot)}
        def get_metadata(self, _agent_id): return dict(self.metadata)
        def update_metadata(self, _agent_id, values):
            self.metadata.update(values)
            return dict(self.metadata)
        def remove(self, _agent_id): self.removed = True
    store = Store()
    controller = AgentController.__new__(AgentController)
    controller.store = store
    controller.snapshot_root = tmp_path / "snapshots"
    controller._runtimes = {}
    first = await controller.reject_submitted_patch("agent", "not suitable")
    second = await controller.reject_submitted_patch("agent", "different reason")
    assert first["patch_rejection"]["reason"] == "not suitable"
    assert second["patch_rejection"] == first["patch_rejection"]
    assert "patch_applied_acknowledgement" not in store.metadata
    assert store.metadata["submitted_head"] == "abc"
    with patch("agent_controller.remove_project_snapshot"):
        result = await controller.reap_agents(["agent"])
    assert result["results"][0]["status"] == "reaped"
    assert artifact.read_text(encoding="utf-8") == "submitted artifact"


@pytest.mark.anyio
async def test_nack_patch_rejects_live_agent_and_invalid_reason() -> None:
    class Store:
        metadata = {"agent_id": "agent", "state": "running", "submitted_head": "abc"}
        def get_metadata(self, _agent_id): return dict(self.metadata)
    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    controller._runtimes = {}
    with pytest.raises(AgentControllerError, match="inactive"):
        await controller.reject_submitted_patch("agent")
    with pytest.raises(AgentControllerError, match="reason"):
        await controller.reject_submitted_patch("agent", "x" * 4001)


@pytest.mark.anyio
async def test_reap_rejects_live_awaiting_review_worker(tmp_path) -> None:
    class Store:
        def get_metadata(self, _agent_id):
            return {"agent_id": "agent", "state": "awaiting_review", "snapshot_root": str(snapshot)}

    snapshot = tmp_path / "snapshots" / "agent"
    snapshot.mkdir(parents=True)
    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    controller.snapshot_root = tmp_path / "snapshots"
    controller._runtimes = {"agent": type("Runtime", (), {"process": type("Process", (), {"returncode": None})()})()}
    with patch("agent_controller.remove_project_snapshot") as remove_snapshot:
        result = await controller.reap_agents(["agent"])
    assert result["results"][0]["status"] == "excluded"
    remove_snapshot.assert_not_called()


@pytest.mark.anyio
async def test_tool_allowlist_rejects_terminal_agent(tmp_path) -> None:
    class Store:
        def get_metadata(self, _agent_id):
            return {"state": "stopped", "snapshot_project": str(tmp_path)}

    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    controller._tool_allowlists = {}
    with pytest.raises(AgentControllerError, match="live agent"):
        await controller.set_agent_tools("agent", [])


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["halted", "stopped"])
async def test_continue_inactive_agent_starts_child_from_snapshot(tmp_path, state) -> None:
    class Store:
        def get_metadata(self, _agent_id):
            return {"agent_id": "old", "state": state, "snapshot_root": str(snapshot_root),
                    "snapshot_project": str(snapshot_project), "name": "Original", "submitted_head": None,
                    "model": "parent-model", "reasoning_effort": "low"}

        def get_history(self, _agent_id):
            return [{"role": "user", "content": "original"}]

        def update_metadata(self, _agent_id, _values):
            return {}

    snapshot_root = tmp_path / "snapshots" / "old"
    snapshot_project = snapshot_root / "project"
    snapshot_project.mkdir(parents=True)
    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    controller.snapshot_root = tmp_path / "snapshots"
    controller._runtimes = {}
    calls = []

    async def start(request, *, source_root=None, **kwargs):
        calls.append((request, source_root, kwargs))
        return {"status": "ok", "agent_id": "new", "state": "running"}

    controller.start_agent = start
    result = await controller.continue_agent("old", [{"role": "user", "content": "more"}], model="override-model", reasoning_effort="high")
    assert result["agent_id"] == "new"
    assert result["parent_agent_id"] == "old"
    assert calls[0][0]["history"] == [
        {"role": "user", "content": "original"}, {"role": "user", "content": "more"}
    ]
    assert calls[0][1] == snapshot_project
    assert calls[0][0]["model"] == "override-model"
    assert calls[0][0]["reasoning_effort"] == "high"
    assert calls[0][2] == {}


@pytest.mark.anyio
async def test_continue_reconciles_pending_operator_call_durably_and_once(tmp_path) -> None:
    call_id = "call-ask-1"
    history = [
        {"role": "user", "content": "do task"},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function", "function": {"name": "ask_operator", "arguments": "{\\\"message\\\":\\\"need input\\\"}"}
        }]},
    ]
    metadata = {"agent_id": "old", "state": "stopped", "stop_reason": "awaiting_command",
                "operator_question": "need input", "operator_response": None,
                "snapshot_root": str(tmp_path / "snapshots" / "old"),
                "snapshot_project": str(tmp_path / "snapshots" / "old" / "project"),
                "name": "Original", "model": "model", "reasoning_effort": "none"}
    class Store:
        def get_metadata(self, _id): return dict(metadata)
        def get_history(self, _id): return list(history)
        def update_metadata(self, _id, values): metadata.update(values); return dict(metadata)
        def append_history(self, _id, values): history.extend(values); return list(history)
    snapshot_project = Path(metadata["snapshot_project"])
    snapshot_project.mkdir(parents=True)
    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    controller.snapshot_root = tmp_path / "snapshots"
    controller._runtimes = {}
    calls = []
    async def start(request, *, source_root=None, **kwargs):
        calls.append(request)
        return {"status": "ok", "agent_id": f"new{len(calls)}", "state": "running"}
    controller.start_agent = start

    await controller.continue_agent("old", [{"role": "user", "content": "operator said yes"}])
    assert history[-1] == {"role": "tool", "tool_call_id": call_id,
                           "content": '{"response": "operator said yes"}'}
    assert calls[0]["history"] == history
    # Simulate retry after recovery; do not append the answer or its tool result again.
    metadata.update(state="stopped", operator_question="need input")
    await controller.continue_agent("old", [{"role": "user", "content": "different retry text"}])
    assert len([m for m in history if m.get("tool_call_id") == call_id]) == 1
    assert calls[1]["history"] == history


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["starting", "running", "stopping", "failed", "reaped"])
async def test_continue_rejects_noncontinuable_lifecycle_states(state: str) -> None:
    class Store:
        def get_metadata(self, _agent_id):
            return {"agent_id": "old", "state": state}

    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    with pytest.raises(AgentControllerError, match=f"cannot continue from state {state}"):
        await controller.continue_agent("old", [{"role": "user", "content": "more"}])


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["awaiting_review", "review_received"])
async def test_continue_rejects_inactive_review_states(state: str) -> None:
    class Store:
        def get_metadata(self, _agent_id):
            return {"agent_id": "old", "state": state}

    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    controller._runtimes = {}
    with pytest.raises(AgentControllerError, match="Only inactive halted or stopped agents"):
        await controller.continue_agent("old", [{"role": "user", "content": "more"}])


@pytest.mark.anyio
async def test_continue_rejects_inactive_submitted_patch_even_when_stopped(tmp_path) -> None:
    class Store:
        def get_metadata(self, _agent_id):
            return {"agent_id": "old", "state": "stopped", "submitted_head": "a" * 40}

    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    controller._runtimes = {}
    with pytest.raises(AgentControllerError, match="submitted patch cannot be restarted"):
        await controller.continue_agent("old", [{"role": "user", "content": "more"}])


@pytest.mark.anyio
async def test_continue_stopped_agent_rejects_missing_or_unsafe_snapshot(tmp_path) -> None:
    class Store:
        def __init__(self, root, project):
            self.root, self.project = root, project

        def get_metadata(self, _agent_id):
            return {"agent_id": "old", "state": "stopped", "snapshot_root": str(self.root),
                    "snapshot_project": str(self.project), "submitted_head": None}

        def get_history(self, _agent_id):
            return []

    snapshots = tmp_path / "snapshots"
    outside = tmp_path / "outside"
    outside.mkdir()
    controller = AgentController.__new__(AgentController)
    controller.snapshot_root = snapshots
    controller._runtimes = {}
    controller.store = Store(snapshots / "old", outside)
    with pytest.raises(AgentControllerError, match="snapshot"):
        await controller.continue_agent("old", [{"role": "user", "content": "more"}])


@pytest.mark.parametrize("name", ["", "  ", "x" * 101, "bad\nname", 7])
def test_start_request_rejects_invalid_name(name: object) -> None:
    with pytest.raises(AgentControllerError, match="name"):
        AgentController._validate_start_request({"schema_version": 1, "task": "task", "name": name})


def test_start_request_accepts_bounded_human_name() -> None:
    history, _calls, _runtime = AgentController._validate_start_request(
        {"schema_version": 1, "task": "task", "name": "Investigate flaky tests"}
    )
    assert history[0]["content"] == "task"



@pytest.mark.anyio
async def test_attention_listing_includes_submitted_and_waiting_agents() -> None:
    class Store:
        def get_metadata(self, agent_id):
            return {"agent_id": agent_id, "state": {"patch": "stopped", "review": "awaiting_review", "command": "halted", "other": "running"}[agent_id], "submitted_head": "abc123" if agent_id == "patch" else None, "stop_reason": "awaiting_command" if agent_id == "command" else None}
    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    async def agents():
        return [controller.store.get_metadata(name) for name in ("patch", "review", "command", "other")]
    controller.list_agents = agents

    result = await controller.list_agents_requiring_attention()
    assert [agent["agent_id"] for agent in result] == ["patch", "review", "command"]
    assert "submitted_patch" in result[0]["attention_reasons"]
    assert result[2]["attention_reasons"] == ["halted", "awaiting_command"]

@pytest.mark.anyio
async def test_attention_listing_hides_acknowledged_and_nacked_submissions() -> None:
    class Store:
        def get_metadata(self, agent_id):
            return {
                "agent_id": agent_id,
                "state": "stopped",
                "submitted_head": "abc",
                "patch_applied_acknowledgement": {"submitted_head": "abc"} if agent_id == "acked" else None,
                "patch_rejection": {"submitted_head": "abc"} if agent_id == "nacked" else None,
            }
    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    async def agents():
        return [controller.store.get_metadata(name) for name in ("acked", "nacked", "pending")]
    controller.list_agents = agents
    result = await controller.list_agents_requiring_attention()
    assert [agent["agent_id"] for agent in result] == ["pending"]

@pytest.mark.anyio
async def test_bulk_reap_preserves_submitted_patch_and_excludes_ineligible(tmp_path) -> None:
    class Store:
        metadata = {
            "clean": {"agent_id": "clean", "state": "stopped", "snapshot_root": str(tmp_path / "clean")},
            "patch": {"agent_id": "patch", "state": "stopped", "submitted_head": "a" * 40},
            "active": {"agent_id": "active", "state": "running"},
        }
        def get_metadata(self, agent_id):
            return dict(self.metadata[agent_id])

    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    async def reap(agent_id):
        assert agent_id == "clean"
        return {"agent_id": agent_id, "state": "reaped"}
    controller._reap_agent = reap

    result = await controller.reap_agents(["clean", "patch", "active"])
    assert [item["status"] for item in result["results"]] == ["reaped", "excluded", "excluded"]
    assert result["results"][1]["submitted_head"] == "a" * 40

@pytest.mark.anyio
async def test_cleanup_dry_run_and_guards_age_operator_question_and_submissions() -> None:
    class Store:
        def get_metadata(self, agent_id):
            return {"agent_id": agent_id}
    controller = AgentController.__new__(AgentController)
    controller.store = Store()
    entries = [
        {"agent_id": "old", "state": "stopped", "created_at": 10},
        {"agent_id": "running", "state": "running", "created_at": 10},
        {"agent_id": "question", "state": "stopped", "created_at": 10, "operator_question": "help?"},
        {"agent_id": "patch", "state": "stopped", "created_at": 10, "submitted_head": "abc"},
        {"agent_id": "new", "state": "stopped", "created_at": 9999},
    ]
    async def agents(): return entries
    controller.list_agents = agents
    async def reap(ids, **kwargs):
        return {"results": [{"agent_id": item, "status": "reaped"} for item in ids]}
    controller.reap_agents = reap
    result = await controller.cleanup_agents(1, dry_run=False, now=86410)
    assert [item["agent_id"] for item in result["results"] if item["status"] == "reaped"] == ["old"]
    reasons = {item["agent_id"]: item.get("reason") for item in result["results"]}
    assert reasons["running"] == "state_not_stopped_or_failed"
    assert reasons["question"] == "unresolved_operator_question"
    assert reasons["patch"] == "submitted_patch_requires_operator_review"

def test_start_request_rejects_non_message_history_entries() -> None:
    with pytest.raises(AgentControllerError, match="message objects"):
        AgentController._validate_start_request(
            {"schema_version": 1, "history": ["not a message"]}
        )
