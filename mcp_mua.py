#!/usr/bin/env python3
"""Standalone read/acknowledge MCP tools for an existing Maildir."""
from __future__ import annotations
import argparse, email, email.policy, fcntl, hashlib, json, mailbox, os, re, time
from pathlib import Path
from typing import Any
from fastmcp import FastMCP
mcp = FastMCP("tgit-mail-mua")
_maildir: Path | None = None
_ID_RE = re.compile(r"<[^<>\s]+>")
def _known_patch_ids() -> set[str]:
    """Load exported patch/cover-letter IDs from review manifests."""
    root = Path(os.environ.get("TGIT_REVIEW_STATE_DIR") or Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "tgit-review").expanduser()
    result: set[str] = set()
    for file in (root / "series").glob("*/manifest.json"):
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
            for revision in data.get("revisions", []) if isinstance(data, dict) else []:
                if isinstance(revision, dict) and isinstance(revision.get("patch_message_ids"), list):
                    result.update(x for x in revision["patch_message_ids"] if isinstance(x, str) and _ID_RE.fullmatch(x))
        except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
            continue
    return result

def _visible(messages, include_unmatched=False):
    if include_unmatched: return messages
    known = _known_patch_ids()
    visible = []
    for item in messages:
        thread = set(_ID_RE.findall(item["in_reply_to"] + " " + item["references"]))
        if thread & known and item["message_id"] not in known: visible.append(item)
    return visible

def _is_maildir(path: Path) -> bool:
    return all((path / name).is_dir() for name in ("new", "cur", "tmp"))
def _resolve_maildir(maildir: str | None, mailbox_name: str | None = None) -> Path:
    path = Path(maildir).expanduser().resolve() if maildir is not None else _maildir
    if path is None: raise ValueError("maildir must be provided or configured with --maildir")
    if _is_maildir(path):
        if mailbox_name is not None: raise ValueError("mailbox selection is not valid for a single Maildir")
        return path
    if not path.is_dir(): raise ValueError("mailbox parent must be an existing directory")
    children = {child.name: child for child in path.iterdir() if child.is_dir() and _is_maildir(child)}
    if mailbox_name is None: raise ValueError("mailbox must select a valid direct child Maildir")
    if mailbox_name not in children: raise ValueError("unknown or invalid mailbox selection")
    return children[mailbox_name]
def _list_mailboxes(maildir: str | None = None) -> list[dict[str, str]]:
    path = Path(maildir).expanduser().resolve() if maildir is not None else _maildir
    if path is None: raise ValueError("maildir must be provided or configured with --maildir")
    if _is_maildir(path): return [{"name":path.name,"path":str(path)}]
    if not path.is_dir(): raise ValueError("mailbox parent must be an existing directory")
    return [{"name":child.name,"path":str(child)} for child in sorted(path.iterdir(),key=lambda p:p.name) if child.is_dir() and _is_maildir(child)]
@mcp.tool()
def list_mailboxes(maildir: str | None = None) -> dict[str, Any]:
    """List valid direct-child mailboxes (or the legacy single Maildir)."""
    try: return {"status":"ok","mailboxes":_list_mailboxes(maildir)}
    except ValueError as exc: return {"status":"error","message":str(exc)}
def _locked_maildir(path: Path):
    fd=os.open(path/".mcp-mua.lock", os.O_CREAT|os.O_RDWR, 0o600); fcntl.flock(fd, fcntl.LOCK_EX); return fd
def _identity(message, raw):
    value=str(message.get("Message-ID", "")).strip()
    return value if _ID_RE.fullmatch(value) else "sha256:"+hashlib.sha256(raw).hexdigest()
def _ack_path(path: Path, requested: list[str], include_unmatched: bool = True) -> dict[str, Any]:
    fd = _locked_maildir(path)
    try:
        messages, _ = _scan(path, include_seen=True)
        messages = _visible(messages, include_unmatched)
        by_id = {}
        for item in messages: by_id.setdefault(item["message_id"], []).append(item)
        unknown = sorted(set(requested) - by_id.keys())
        if unknown: return {"status":"error","message":"Unknown or already acknowledged message IDs","unknown_message_ids":unknown,"acknowledged_message_ids":[]}
        box = mailbox.Maildir(str(path), create=False)
        for mid in requested:
            for item in by_id[mid]:
                if not item["seen"]: box.set_flags(item["maildir_key"], "S")
        return {"status":"ok","acknowledged_message_ids":requested}
    finally: os.close(fd)
def _body(message):
    parts=message.walk() if message.is_multipart() else [message]; bodies=[]
    for part in parts:
        if part.get_content_maintype()!="text" or part.get_content_disposition()=="attachment": continue
        try: bodies.append(str(part.get_content()))
        except (LookupError, UnicodeError, email.errors.MessageError):
            payload=part.get_payload(decode=True)
            if payload is not None: bodies.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
    return "\n".join(bodies)
def _scan(path, include_seen=False):
    box=mailbox.Maildir(str(path), create=False); messages=[]; malformed=[]
    for key in sorted(box.keys()):
        try:
            with box.get_file(key) as stream: raw=stream.read()
            msg=email.message_from_bytes(raw, policy=email.policy.default)
            if msg.defects:
                malformed.append({"key":key,"error":str(msg.defects[0])}); continue
            seen = "S" in box.get_flags(key)
            messages.append({"seen":seen,"message_id":_identity(msg,raw),"from":str(msg.get("From","")),"to":str(msg.get("To","")),"date":str(msg.get("Date","")),"subject":str(msg.get("Subject","")),"in_reply_to":str(msg.get("In-Reply-To","")),"references":str(msg.get("References","")),"body":_body(msg),"maildir_key":key})
        except (OSError, KeyError, email.errors.MessageError, ValueError) as exc: malformed.append({"key":key,"error":str(exc)})
    return (messages if include_seen else [item for item in messages if not item["seen"]]),malformed
@mcp.tool()
def read_all_new_mail(maildir: str | None = None, mailbox_name: str | None = None, limit:int=100, offset:int=0, include_unmatched:bool=False)->dict[str,Any]:
    """Read matching review replies; include_unmatched opts into standalone Maildir use."""
    if not isinstance(limit,int) or isinstance(limit,bool) or not 1<=limit<=1000: return {"status":"error","message":"limit must be an integer from 1 to 1000"}
    if not isinstance(offset,int) or isinstance(offset,bool) or offset<0: return {"status":"error","message":"offset must be a nonnegative integer"}
    try: path = _resolve_maildir(maildir, mailbox_name)
    except ValueError as exc: return {"status":"error","message":str(exc)}
    fd=_locked_maildir(path)
    try:
        messages,malformed=_scan(path); messages=_visible(messages, include_unmatched); start=min(offset,len(messages))
        return {"status":"ok","messages":messages[start:start+limit],"total":len(messages),"offset":offset,"limit":limit,"has_more":start+limit<len(messages),"malformed":malformed}
    finally: os.close(fd)
@mcp.tool()
def wait_for_mail(maildir: str | None = None, mailbox_name: str | None = None, timeout: float = 30, poll_interval: float = 1, include_unmatched: bool = False)->dict[str,Any]:
    """Wait for visible mail; timeout defaults to 30s and is capped at 3600s."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 <= timeout <= 3600: return {"status":"error","message":"timeout must be a number from 0 to 3600 seconds"}
    if isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float)) or not 0.05 <= poll_interval <= 30: return {"status":"error","message":"poll_interval must be a number from 0.05 to 30 seconds"}
    try: path = _resolve_maildir(maildir, mailbox_name)
    except ValueError as exc: return {"status":"error","message":str(exc)}
    deadline = time.monotonic() + timeout
    while True:
        fd = _locked_maildir(path)
        try:
            messages, malformed = _scan(path); messages = _visible(messages, include_unmatched)
            if messages: return {"status":"ok","messages":messages,"total":len(messages),"malformed":malformed}
        finally: os.close(fd)
        remaining = deadline - time.monotonic()
        if remaining <= 0: return {"status":"timeout","messages":[],"total":0}
        time.sleep(min(poll_interval, remaining))

def acknowledge_mail(maildir: str | None = None, mailbox_name: str | None = None, message_id:str="", message_ids:list[str]|None=None, include_unmatched:bool=False)->dict[str,Any]:
    """Mark matching review replies Seen; include_unmatched enables standalone use."""
    requested=list(message_ids) if message_ids is not None else ([message_id] if message_id else [])
    if not requested or any(not isinstance(x,str) or not x for x in requested): return {"status":"error","message":"Provide a message_id or non-empty message_ids"}
    if len(requested)>1000: return {"status":"error","message":"At most 1000 IDs can be acknowledged at once"}
    try: path = _resolve_maildir(maildir, mailbox_name)
    except ValueError as exc: return {"status":"error","message":str(exc)}
    return _ack_path(path, requested, include_unmatched)
def main():
    parser=argparse.ArgumentParser(description=__doc__); parser.add_argument("--maildir",help="Default existing Maildir path (can be overridden per tool call)"); args=parser.parse_args()
    global _maildir
    _maildir=Path(args.maildir).expanduser().resolve() if args.maildir else None
    if _maildir is not None:
        try: _resolve_maildir(str(_maildir))
        except ValueError as exc: parser.error(str(exc))
    mcp.run()
if __name__=="__main__": main()
