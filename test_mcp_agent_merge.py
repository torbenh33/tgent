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


def test_local_setup_configures_distinct_mirror_remote(tmp_path, monkeypatch):
    project = tmp_path / "project"
    repo(project)
    state = tmp_path / "state"
    mirror = state / "project-mirrors" / __import__("hashlib").sha256(str(project.resolve()).encode()).hexdigest()[:16] / "root"
    mirror.mkdir(parents=True)
    git(mirror, "init", "--bare", "-q")
    monkeypatch.setattr(mcp_agent, "_STATE_ROOT", state)
    monkeypatch.setattr(mcp_agent, "_remote_adapter", lambda: None)
    result = asyncio.run(mcp_agent.setup_agent_submission_remote(str(project)))
    assert result["status"] == "ok"
    assert result["remote"] == "tgit-local-submissions"
    assert git(project, "remote", "get-url", "tgit-local-submissions") == str(mirror)
    assert git(project, "config", "--get", "remote.tgit-local-submissions.fetch") == "+refs/agent-submissions/*:refs/remotes/tgit-local-submissions/agent-submissions/*"


def test_remote_setup_configures_remote_submission_remote(tmp_path, monkeypatch):
    project = tmp_path / "project"
    repo(project)
    class Config: ssh_host = "agent@example"
    class Adapter:
        config = Config()
        def get_project_repository(self, path): return "/srv/mirrors/project/root"
    monkeypatch.setattr(mcp_agent, "_remote_adapter", lambda: Adapter())
    result = asyncio.run(mcp_agent.setup_agent_submission_remote(str(project)))
    assert result["status"] == "ok"
    assert result["remote"] == "tgit-submissions"
    assert git(project, "remote", "get-url", "tgit-submissions") == "agent@example:/srv/mirrors/project/root"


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
