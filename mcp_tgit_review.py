#!/usr/bin/env python3
"""MCP tools for local LKML-style patch review through Mutt.

Run normally as an MCP server.  Run with ``--capture-mail`` as Mutt's local
sendmail command: stdin is stored in a private spool and is never delivered.
"""

from __future__ import annotations

import argparse
import email
import email.policy
import hashlib
import json
import mailbox
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

mcp = FastMCP("tgit-review")

@dataclass(frozen=True)
class ReviewPaths:
    """Filesystem locations used by the review importer and mail capture."""

    state_root: Path
    series_root: Path
    mail_spool: Path
    list_inbox: Path

    @classmethod
    def from_environment(cls) -> ReviewPaths:
        state_root = Path(
            os.environ.get("TGIT_REVIEW_STATE_DIR")
            or Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "tgit-review"
        ).expanduser()
        return cls(
            state_root=state_root,
            series_root=state_root / "series",
            mail_spool=Path(os.environ.get("TGIT_REVIEW_MAILDIR") or state_root / "incoming").expanduser(),
            list_inbox=Path(os.environ.get("TGIT_REVIEW_LIST_INBOX") or state_root / "list-inbox").expanduser(),
        )


DEFAULT_PATHS = ReviewPaths.from_environment()
# Keep these names for callers that use the server's default locations.
STATE_ROOT = DEFAULT_PATHS.state_root
MAIL_SPOOL = DEFAULT_PATHS.mail_spool
SERIES_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


def _git(repo_path: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", repo_path, *args], capture_output=True, text=True, check=False)



def _resolve_repo(repo_path: str) -> tuple[str | None, str | None]:
    path = os.path.realpath(os.path.abspath(os.path.expanduser(repo_path or ".")))
    proc = _git(path, ["rev-parse", "--show-toplevel"])
    if proc.returncode:
        return None, proc.stderr.strip() or "Path is not inside a Git repository."
    return os.path.realpath(proc.stdout.strip()), None

def _state_dirs(paths: ReviewPaths = DEFAULT_PATHS) -> None:
    """Create the state directories with private permissions."""
    for path in (paths.state_root, paths.series_root, paths.mail_spool):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The spool itself is a Maildir, so captured messages can be opened directly
    # by Mutt and new submissions appear in its new/ folder.
    for name in ("cur", "new", "tmp"):
        (paths.mail_spool / name).mkdir(mode=0o700, exist_ok=True)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    _atomic_write(path, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode())


def _safe_series_id(series_id: str) -> bool:
    return bool(SERIES_ID_RE.fullmatch(series_id))

def _load_manifest(series_id: str, paths: ReviewPaths = DEFAULT_PATHS) -> tuple[dict[str, Any] | None, Path]:
    """Load a series manifest from the selected review state directory."""
    path = paths.series_root / series_id / "manifest.json"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, path
    except (OSError, json.JSONDecodeError) as err:
        raise ValueError(f"Could not read series manifest: {err}") from err
    if not isinstance(manifest, dict):
        raise ValueError("Invalid series manifest.")
    return manifest, path


def _commit(repo: str, ref: str, name: str) -> tuple[str | None, str | None]:
    proc = _git(repo, ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"])
    if proc.returncode:
        return None, f"{name} does not resolve to a commit: {ref}"
    return proc.stdout.strip(), None


def _parse_mbox(raw: bytes) -> list[Message]:
    with tempfile.NamedTemporaryFile() as handle:
        handle.write(raw)
        handle.flush()
        box = mailbox.mbox(
            handle.name,
            factory=lambda source: email.message_from_binary_file(source, policy=email.policy.default),
        )
        try:
            return list(box)
        finally:
            box.close()



def _serialize_mbox(messages: list[Message]) -> bytes:
    """Serialize messages as an mbox after any header/body edits."""
    with tempfile.NamedTemporaryFile() as handle:
        box = mailbox.mbox(handle.name)
        try:
            for message in messages:
                box.add(message)
            box.flush()
        finally:
            box.close()
        handle.seek(0)
        return handle.read()


def _message_id(message: Message) -> str | None:
    value = message.get("Message-ID")
    return str(value).strip() if value else None


def _deliver_messages_to_maildirs(messages: list[Message], paths: ReviewPaths = DEFAULT_PATHS) -> None:
    """Materialize in the list inbox, then idempotently copy to operator delivery."""
    for destination in (paths.list_inbox, paths.mail_spool):
        for folder in ("cur", "new", "tmp"):
            (destination / folder).mkdir(mode=0o700, parents=True, exist_ok=True)
        maildir = mailbox.Maildir(destination, create=True)
        try:
            existing_ids = {
                message_id
                for _key, message in maildir.iteritems()
                if (message_id := _message_id(message)) is not None
            }
            for message in messages:
                message_id = _message_id(message)
                if message_id is None:
                    raise ValueError("List delivery requires a stable Message-ID")
                if message_id not in existing_ids:
                    maildir.add(message)
                    existing_ids.add(message_id)
        finally:
            maildir.close()


def _import_patches_to_maildir(patches: list[Message], paths: ReviewPaths = DEFAULT_PATHS) -> None:
    """Materialize imported patches in the list inbox and operator delivery Maildir."""
    _deliver_messages_to_maildirs(patches, paths)


def _body(message: Message) -> str:
    if message.is_multipart():
        part = next(
            (candidate for candidate in message.walk() if candidate.get_content_type() == "text/plain" and not candidate.get_filename()),
            None,
        )
        if part is None:
            return ""
    else:
        part = message
    try:
        content = part.get_content()
        return content if isinstance(content, str) else str(content)
    except (LookupError, UnicodeError, AttributeError):
        payload = part.get_payload(decode=True) or b""
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace")



def import_patch_series(
    raw: bytes,
    *,
    base: str,
    submitted_head: str,
    repo_path: str = ".",
    series_id: str,
    paths: ReviewPaths = DEFAULT_PATHS,
    redeliver_existing: bool = True,
    submission_version: int | None = None,
) -> dict[str, Any]:
    """Validate and import a complete remote mbox into the review Maildir.

    The supplied cover letter is retained verbatim (and is therefore authored
    by the remote agent); patch Message-IDs are not regenerated.
    """
    if len(raw) > 16 * 1024 * 1024:
        return {"status": "error", "message": "Mbox exceeds 16 MiB limit."}
    if not isinstance(submitted_head, str) or re.fullmatch(r"[0-9a-fA-F]{40,64}", submitted_head) is None:
        return {"status": "error", "message": "Invalid submitted head identity."}
    if not _safe_series_id(series_id):
        return {"status": "error", "message": "Invalid series identity."}
    repo, error = _resolve_repo(repo_path)
    if error or repo is None:
        return {"status": "error", "message": error or "Invalid repository."}
    base_sha, error = _commit(repo, base, "base")
    if error:
        return {"status": "error", "message": error}
    try:
        messages = _parse_mbox(raw)
    except (OSError, mailbox.Error, email.errors.MessageError) as err:
        return {"status": "error", "message": f"Malformed mbox: {err}"}
    if len(messages) < 2 or not all(_message_id(message) for message in messages):
        return {"status": "error", "message": "Mbox must contain a cover letter and patches with Message-IDs."}
    ids = [_message_id(message) for message in messages]
    if len(set(ids)) != len(ids):
        return {"status": "error", "message": "Mbox contains duplicate Message-IDs."}
    # Reconstruct in a private temporary clone, never touching the operator worktree.
    with tempfile.TemporaryDirectory(prefix="tgit-remote-review-") as temporary:
        clone = Path(temporary) / "repo"
        proc = subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout", repo, str(clone)], capture_output=True)
        if proc.returncode:
            return {"status": "error", "message": "Could not create isolated validation clone."}
        for args in (["checkout", "--quiet", "--detach", base_sha],):
            checkout = _git(str(clone), list(args))
        patches = _serialize_mbox(messages[1:])
        patch_file = Path(temporary) / "patches.mbox"
        patch_file.write_bytes(patches)
        applied = subprocess.run(["git", "-C", str(clone), "-c", "user.name=Review Import", "-c", "user.email=review@localhost", "am", "--committer-date-is-author-date", str(patch_file)], capture_output=True)
        if checkout.returncode or applied.returncode:
            return {"status": "error", "message": "Mbox does not apply cleanly to the declared base."}
        reconstructed = _git(str(clone), ["rev-parse", "HEAD"])
        if reconstructed.returncode or reconstructed.stdout.strip() == base_sha:
            return {"status": "error", "message": "Mbox produced no reconstructed commits."}
    _state_dirs(paths)
    manifest, manifest_path = _load_manifest(series_id, paths)
    if manifest is None:
        directory = paths.series_root / series_id
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        manifest_path = directory / "manifest.json"
        manifest = {"series_id": series_id, "repo_path": repo, "created_at": int(time.time()), "revisions": [], "acknowledged_review_ids": [], "remote_provenance": []}
    if manifest.get("repo_path") != repo:
        return {"status": "error", "message": "Series belongs to a different repository."}
    provenance = manifest.setdefault("remote_provenance", [])
    if submission_version is not None:
        if type(submission_version) is not int or submission_version < 1:
            return {"status": "error", "message": "Invalid submission version."}
        existing_version = next((item for item in manifest["revisions"] if item.get("revision") == submission_version), None)
        if existing_version is not None:
            # Declared remote version is the identity. Artifact digest and generated
            # message IDs can change across fetches; never create a revision or redeliver.
            return {"status": "ok", "series_id": series_id, "revision": submission_version, "idempotent": True}
    digest = hashlib.sha256(raw).hexdigest()
    if submission_version is None and any(item.get("artifact_sha256") == digest for item in provenance):
        if redeliver_existing:
            try:
                _import_patches_to_maildir(messages, paths)
            except (OSError, mailbox.Error) as err:
                return {"status": "error", "message": f"Could not import mbox messages: {err}"}
        return {"status": "ok", "series_id": series_id, "revision": next((item["revision"] for item in manifest["revisions"] if item.get("artifact_sha256") == digest), None), "idempotent": True}
    revision_number = submission_version if submission_version is not None else len(manifest["revisions"]) + 1
    directory = manifest_path.parent
    mbox_path = directory / f"v{revision_number}.mbox"
    _atomic_write(mbox_path, raw)
    digest = hashlib.sha256(raw).hexdigest()
    revision = {"revision": revision_number, "base": base_sha, "head": submitted_head, "commit_count": len(messages)-1, "patch_message_ids": ids, "mbox_path": str(mbox_path), "artifact_sha256": digest, "created_at": int(time.time())}
    # Deliver before marking imported. Maildir writes deduplicate message bytes;
    # if persistence fails a retry is safe and the version remains retryable.
    try:
        _import_patches_to_maildir(messages, paths)
    except (OSError, mailbox.Error) as err:
        return {"status": "error", "message": f"Could not import mbox messages: {err}"}
    manifest["revisions"].append(revision)
    provenance.append({"artifact_sha256": digest, "submitted_head": submitted_head, "base": base_sha})
    _write_manifest(manifest_path, manifest)
    return {"status": "ok", "series_id": series_id, **revision}




def capture_mail() -> int:
    """Save sendmail stdin in the spool and return success without delivery."""
    try:
        raw = sys.stdin.buffer.read()
        if not raw.strip():
            print("tgit review capture: empty message", file=sys.stderr)
            return 1
        _state_dirs()
        digest = hashlib.sha256(raw).hexdigest()
        # A stable content-addressed filename makes repeated Mutt submissions idempotent.
        target = MAIL_SPOOL / "new" / digest
        temporary = MAIL_SPOOL / "tmp" / f"{digest}.{os.getpid()}.{os.urandom(4).hex()}"
        already_captured = target.exists() or any((MAIL_SPOOL / "cur").glob(f"{digest}*"))
        if not already_captured:
            _atomic_write(temporary, raw)
            try:
                os.replace(temporary, target)
            finally:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass
        return 0
    except OSError as err:
        print(f"tgit review capture: {err}", file=sys.stderr)
        return 1


def _install_mutt_sendmail(path: str) -> int:
    """Install an executable wrapper for Mutt's local sendmail command."""
    target = Path(path).expanduser().absolute()
    python = shlex.quote(os.path.abspath(sys.executable))
    script = shlex.quote(os.path.realpath(__file__))
    default_maildir = shlex.quote(str(DEFAULT_PATHS.mail_spool))
    mailcap = Path.home() / ".mailcap"
    mailcap_setting = shlex.quote(f'set mailcap_path="{mailcap}"')
    mutt_sendmail = str(target).replace("\\", "\\\\").replace('"', '\\"')
    sendmail_setting = shlex.quote(f'set sendmail="{mutt_sendmail}"')
    smtp_setting = shlex.quote('set smtp_url=""')
    # Do not let the user's regular Mutt sent-mail settings copy review mail
    # into a provider-synced folder.
    copy_setting = shlex.quote("set copy=no")
    record_setting = shlex.quote('set record=""')
    contents = f'''#!/bin/sh
# Mutt calls this with sendmail flags; no flags launches the review Maildir.
if [ "$#" -gt 0 ]; then
    case "$1" in
        -*) exec {python} {script} --capture-mail "$@" ;;
    esac
    maildir=$1
    shift
else
    maildir=${{TGIT_REVIEW_MAILDIR:-}}
    [ -n "$maildir" ] || maildir={default_maildir}
fi
config_home=${{XDG_CONFIG_HOME:-$HOME/.config}}
muttrc=$config_home/tgent/muttrc
if [ -d "$muttrc" ]; then
    echo "Mutt config path is a directory: $muttrc" >&2
    exit 1
fi
if [ ! -e "$muttrc" ]; then
    config_dir=$config_home/tgent
    if ! mkdir -p "$config_dir"; then
        echo "Could not create Mutt config directory: $config_dir" >&2
        exit 1
    fi
    tmp=$(mktemp "$config_dir/.muttrc.XXXXXX") || {{ echo "Could not create temporary Mutt config in $config_dir" >&2; exit 1; }}
    trap 'rm -f "$tmp"' EXIT HUP INT TERM
    if ! (umask 077; cat > "$tmp" <<'TGIT_MUTTRC'
# Local review message presentation. Customize this file freely.
set pager="glow -p"
set mailcap_path="~/.mailcap"
TGIT_MUTTRC
    ); then
        echo "Could not write Mutt config: $tmp" >&2
        exit 1
    fi
    if ! ln "$tmp" "$muttrc" 2>/dev/null; then
        if [ -e "$muttrc" ] || [ -L "$muttrc" ]; then
            : # Another invocation created it; never overwrite it.
        else
            echo "Could not install Mutt config: $muttrc" >&2
            exit 1
        fi
    fi
    rm -f "$tmp"
    trap - EXIT HUP INT TERM
fi
exec mutt -F "$muttrc" -e {sendmail_setting} -e {smtp_setting} -e {copy_setting} -e {record_setting} -e {mailcap_setting} -e 'set folder=\\"$maildir\\"' -e 'set spoolfile=\\"$maildir\\"' -e 'set mbox=\\"$maildir\\"' -e 'set pager=\\"glow -p\\"' -f "$maildir" "$@"
'''

    mailcap_entry = "text/markdown; glow -p %s; copiousoutput\ntext/plain; glow -p %s; copiousoutput\ntext/x-diff; delta --paging=always %s; copiousoutput\napplication/x-patch; delta --paging=always %s; copiousoutput\n"
    try:
        existing = mailcap.read_text(encoding="utf-8") if mailcap.exists() else ""
        present_types = {line.split(";", 1)[0].strip() for line in existing.splitlines() if ";" in line}
        additions = [line for line in mailcap_entry.splitlines() if line.split(";", 1)[0] not in present_types]
        if additions:
            mailcap.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            mailcap.write_text(existing.rstrip() + "\n" + "\n".join(additions) + "\n", encoding="utf-8")
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{target.name}-", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(contents)
                handle.flush()
                os.fsync(handle.fileno())
                os.fchmod(handle.fileno(), 0o700)
            os.replace(temporary, target)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    except OSError as err:
        print(f"Could not install Mutt sendmail wrapper: {err}", file=sys.stderr)
        return 1

    mutt_path = str(target).replace("\\\\", "\\\\\\\\").replace('"', '\\"')
    print(f"Installed Mutt sendmail/launcher wrapper: {target}")
    print(f'Run `{target}` to open the review Maildir in Mutt.')
    print(f'Run `{target} /path/to/Maildir` to open a specific Maildir.')
    print("Mutt sendmail setting: handled by the wrapper when invoked with sendmail flags.")
    return 0


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Git patch review MCP server")
    parser.add_argument("--capture-mail", action="store_true", help="Capture sendmail stdin locally; do not deliver it")
    parser.add_argument(
        "--install-mutt-sendmail",
        metavar="PATH",
        help="write an executable Mutt sendmail wrapper at PATH",
    )
    # Mutt appends normal sendmail flags and recipient addresses to this command.
    args, _mutt_sendmail_args = parser.parse_known_args(argv)
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    if args.install_mutt_sendmail:
        return _install_mutt_sendmail(args.install_mutt_sendmail)
    if args.capture_mail:
        return capture_mail()
    mcp.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

