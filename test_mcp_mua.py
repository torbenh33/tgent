import mailbox
from pathlib import Path
import pytest
import mcp_mua

@pytest.fixture
def maildir(tmp_path, monkeypatch):
    path=tmp_path/"mail"; box=mailbox.Maildir(path, create=True)
    monkeypatch.setattr(mcp_mua, "_maildir", path)
    return box

def add(box, mid, subject="test"):
    return box.add(f"Message-ID: {mid}\nFrom: sender@example.com\nSubject: {subject}\nContent-Type: text/plain; charset=utf-8\n\nbody\n")

def listing(**kwargs): return mcp_mua.read_all_new_mail(include_unmatched=True, **kwargs)

def test_agent_mailbox_lifecycle_and_isolation(tmp_path):
    from agent_controller import AgentController
    controller = object.__new__(AgentController)
    controller.store = type("Store", (), {"state_root": tmp_path})()
    root = tmp_path / "mailboxes"
    root.mkdir(mode=0o700)
    for aid in ("agent-one", "agent-two"):
        path = root / aid
        path.mkdir(mode=0o700)
        mailbox.Maildir(str(path), create=True).close()
        for name in ("new", "cur", "tmp"): (path / name).mkdir(mode=0o700)
        for sub in path.iterdir(): sub.chmod(0o700)
    one = controller._agent_mailbox("agent-one")
    two = controller._agent_mailbox("agent-two")
    add(mailbox.Maildir(str(one), create=False), "<one@example>")
    assert [m["message_id"] for m in __import__("mcp_mua")._scan(one)[0]] == ["<one@example>"]
    assert __import__("mcp_mua")._scan(two)[0] == []
    controller._remove_agent_mailbox("agent-one")
    assert not one.exists()
    assert two.exists()

def test_agent_mailbox_refuses_symlink_cleanup(tmp_path):
    from agent_controller import AgentController, AgentControllerError
    controller = object.__new__(AgentController)
    controller.store = type("Store", (), {"state_root": tmp_path})()
    root = tmp_path / "mailboxes"; root.mkdir()
    target = tmp_path / "target"; target.mkdir()
    (root / "agent-one").symlink_to(target)
    with pytest.raises(AgentControllerError): controller._remove_agent_mailbox("agent-one")
    assert target.exists()

def test_wait_for_mail_immediate_timeout_and_validation(maildir):
    add(maildir, "<waiting@example>")
    result = mcp_mua.wait_for_mail(include_unmatched=True, timeout=0)
    assert result["status"] == "ok"
    assert result["messages"][0]["message_id"] == "<waiting@example>"
    assert mcp_mua.wait_for_mail(include_unmatched=True, timeout=0)["status"] == "ok"
    empty = mailbox.Maildir(str(maildir._path) + "2", create=True)
    assert mcp_mua.wait_for_mail(maildir=empty._path, timeout=0)["status"] == "timeout"
    assert mcp_mua.wait_for_mail(maildir=empty._path, timeout=3601)["status"] == "error"
    assert mcp_mua.wait_for_mail(maildir=empty._path, timeout=True)["status"] == "error"
    assert mcp_mua.wait_for_mail(maildir=empty._path, poll_interval=0)["status"] == "error"

def test_read_and_single_ack(maildir):
    key=add(maildir,"<one@example>")
    assert [m["message_id"] for m in listing()["messages"]]==["<one@example>"]
    assert listing()["messages"]
    assert mcp_mua.acknowledge_mail(include_unmatched=True, message_id="<one@example>")["status"]=="ok"
    assert listing()["messages"]==[]
    assert "S" in maildir.get_flags(key)

def test_cur_seen_and_unseen_filter(maildir):
    seen=add(maildir,"<seen@example>"); unseen=add(maildir,"<unseen@example>")
    maildir.set_flags(seen,"S")
    result=listing()
    assert [m["message_id"] for m in result["messages"]]==["<unseen@example>"]
    # Cur itself does not imply acknowledged.
    assert maildir.get_flags(unseen)==""

def test_bulk_repeat_ack(maildir):
    add(maildir,"<a@example>"); add(maildir,"<b@example>")
    ack=mcp_mua.acknowledge_mail(include_unmatched=True, message_ids=["<a@example>","<b@example>"])
    assert ack["status"]=="ok"
    assert listing()["messages"]==[]
    assert mcp_mua.acknowledge_mail(include_unmatched=True, message_ids=["<a@example>","<b@example>"])["status"]=="ok"

def test_ack_read_after_seen_again_is_idempotent(maildir):
    add(maildir,"<x@example>")
    mcp_mua.acknowledge_mail(include_unmatched=True, message_id="<x@example>")
    assert listing()["total"]==0
    assert mcp_mua.acknowledge_mail(include_unmatched=True, message_id="<x@example>")["status"]=="ok"

def test_maildir_isolation(tmp_path, monkeypatch):
    paths=[]
    for name,mid in (("one","<one@example>"),("two","<two@example>")):
        box=mailbox.Maildir(tmp_path/name,create=True); add(box,mid); paths.append((box,mid))
    monkeypatch.setattr(mcp_mua,"_maildir",tmp_path/"one")
    assert [m["message_id"] for m in listing()["messages"]]==["<one@example>"]
    mcp_mua.acknowledge_mail(include_unmatched=True, message_id="<one@example>")
    monkeypatch.setattr(mcp_mua,"_maildir",tmp_path/"two")
    assert [m["message_id"] for m in listing()["messages"]]==["<two@example>"]

def test_malformed_and_missing_id_fallback(maildir):
    key=maildir.add("Subject: no id\n\nbody")
    next(path for folder in ("new", "cur") for path in (Path(maildir._path) / folder).iterdir() if key in path.name).write_bytes(b"not a header\nSubject: bad\n\nbody")
    result=listing()
    assert len(result["malformed"])==1
    # Deterministic identity for valid messages lacking Message-ID.
    valid=maildir.add("Subject: fallback\n\nbody")
    first=listing()["messages"]
    item=next(x for x in first if x["maildir_key"]==valid)
    assert item["message_id"].startswith("sha256:")
    assert next(x for x in listing()["messages"] if x["maildir_key"]==valid)["message_id"]==item["message_id"]

def test_explicit_maildir_overrides_default(tmp_path, monkeypatch):
    default=mailbox.Maildir(tmp_path/"default",create=True); add(default,"<default@example>")
    explicit=mailbox.Maildir(tmp_path/"explicit",create=True); add(explicit,"<explicit@example>")
    monkeypatch.setattr(mcp_mua,"_maildir",Path(default._path))
    assert [m["message_id"] for m in mcp_mua.read_all_new_mail(maildir=str(explicit._path),include_unmatched=True)["messages"]]==["<explicit@example>"]
    ack=mcp_mua.acknowledge_mail(include_unmatched=True, maildir=str(explicit._path),message_id="<explicit@example>")
    assert ack["status"]=="ok"
    assert [m["message_id"] for m in listing()["messages"]]==["<default@example>"]

def test_missing_maildir_and_invalid_explicit_path(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_mua,"_maildir",None)
    assert mcp_mua.read_all_new_mail()["status"]=="error"
    assert mcp_mua.read_all_new_mail(maildir=str(tmp_path/"missing"))["status"]=="error"

def test_pagination(maildir):
    add(maildir,"<a@example>"); add(maildir,"<b@example>")
    first=listing(limit=1)
    assert first["has_more"] and len(first["messages"])==1
    assert listing(limit=1,offset=1)["messages"][0]["message_id"] != first["messages"][0]["message_id"]

def test_default_only_review_reply_and_ack_filter(maildir, tmp_path, monkeypatch):
    monkeypatch.setenv("TGIT_REVIEW_STATE_DIR", str(tmp_path / "state"))
    manifest = tmp_path / "state/series/demo/manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"revisions":[{"patch_message_ids":["<patch@example>","<cover@example>"]}]}')
    reply = maildir.add("Message-ID: <reply@example>\nIn-Reply-To: <patch@example>\nReferences: <cover@example> <patch@example>\n\nreply")
    outbound = maildir.add("Message-ID: <patch@example>\n\npatch")
    unrelated = maildir.add("Message-ID: <other@example>\n\nunrelated")
    result = mcp_mua.read_all_new_mail()
    assert [item["message_id"] for item in result["messages"]] == ["<reply@example>"]
    denied = mcp_mua.acknowledge_mail(message_id="<other@example>")
    assert denied["status"] == "error"
    assert "S" not in maildir.get_flags(unrelated)
    assert "S" not in maildir.get_flags(outbound)
    assert mcp_mua.acknowledge_mail(message_id="<reply@example>")["status"] == "ok"



def test_parent_enumeration_and_selection_isolation(tmp_path, monkeypatch):
    parent=tmp_path/"lists"; parent.mkdir()
    one=mailbox.Maildir(parent/"one",create=True); two=mailbox.Maildir(parent/"two",create=True)
    add(one,"<one@example>"); add(two,"<two@example>")
    invalid=parent/"bad"; invalid.mkdir()
    nested=mailbox.Maildir(invalid/"nested",create=True); add(nested,"<nested@example>")
    monkeypatch.setattr(mcp_mua,"_maildir",parent)
    listed=mcp_mua.list_mailboxes()
    assert [item["name"] for item in listed["mailboxes"]]==["one","two"]
    assert mcp_mua.read_all_new_mail(include_unmatched=True)["status"]=="error"
    assert [m["message_id"] for m in mcp_mua.read_all_new_mail(mailbox_name="one",include_unmatched=True)["messages"]]==["<one@example>"]
    assert mcp_mua.acknowledge_mail(mailbox_name="one",include_unmatched=True,message_id="<two@example>")["status"]=="error"
    assert mcp_mua.read_all_new_mail(mailbox_name="bad",include_unmatched=True)["status"]=="error"
    assert mcp_mua.read_all_new_mail(mailbox_name="nested",include_unmatched=True)["status"]=="error"
