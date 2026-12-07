import asyncio
import json
import subprocess

import mcp_agent


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def repo(path):
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    (path / "base").write_text("base")
    git(path, "add", ".")
    git(path, "commit", "-qm", "base")


def test_local_merge_fetches_registered_mirror(tmp_path, monkeypatch):
    destination, mirror = tmp_path / "dest", tmp_path / "mirror"
    repo(destination); repo(mirror)
    (mirror / "change").write_text("submitted")
    git(mirror, "add", "."); git(mirror, "commit", "-qm", "submitted")
    head = git(mirror, "rev-parse", "HEAD")
    git(mirror, "update-ref", "refs/agent-submissions/agent/v1", head)
    (tmp_path / "state" / "submissions" / "agent").mkdir(parents=True)
    (tmp_path / "state" / "submissions" / "agent" / "v1.json").write_text(json.dumps({"agent_id":"agent", "version":1, "submission_id":"agent-v1", "ref":"refs/agent-submissions/agent/v1", "commit_id":head}))
    class Store:
        def get_metadata(self, identity): return {"project_mirror": str(mirror)}
    class Controller:
        store = Store()
        async def stop_agent(self, identity): return {}
        async def acknowledge_submitted_patch_applied(self, identity): return {}
    monkeypatch.setattr(mcp_agent, "_STATE_ROOT", tmp_path / "state")
    monkeypatch.setattr(mcp_agent, "_controller", lambda: Controller())
    monkeypatch.setattr(mcp_agent, "_remote_adapter", lambda: None)
    result = asyncio.run(mcp_agent.merge_agent_submission("agent", 1, str(destination)))
    assert result["status"] == "ok"
    assert (destination / "change").read_text() == "submitted"
