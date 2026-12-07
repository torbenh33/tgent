import os
import subprocess
from typing import Any

from fastmcp import FastMCP
from git_patch_selection import build_selected_patch, normalize_selected_line_numbers

mcp = FastMCP("tgit")

SUBMISSION_REMOTE_NAME = "tgit-submissions"


def _resolve_repo_path(repo_path: str | None) -> str:
    candidate = repo_path.strip() if isinstance(repo_path, str) else ""
    return candidate or "."


def _git_command(repo_path: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    cmd = ["git"]
    target_repo = _resolve_repo_path(repo_path)
    cmd.extend(["-C", target_repo])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )



def _render_diff_with_delta(diff_text: str) -> tuple[str, str | None]:
    if not diff_text:
        return "", None

    delta_proc = subprocess.run(
        ["delta", "-n", "--hunk-header-style=omit", "--paging=never"],
        input=diff_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if delta_proc.returncode != 0:
        return diff_text, delta_proc.stderr
    return delta_proc.stdout, None



def _read_commit_rules(repo_path: str) -> dict[str, Any]:
    target_repo = _resolve_repo_path(repo_path)
    rules_path = os.path.join(target_repo, "COMMIT_RULES.md")

    try:
        with open(rules_path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except FileNotFoundError:
        return {
            "status": "ok",
            "repo_path": target_repo,
            "rules_path": "COMMIT_RULES.md",
            "exists": False,
            "content": "",
        }
    except OSError as err:
        return {
            "status": "error",
            "repo_path": target_repo,
            "rules_path": "COMMIT_RULES.md",
            "exists": False,
            "message": "Failed to read commit rules.",
            "error": str(err),
        }

    return {
        "status": "ok",
        "repo_path": target_repo,
        "rules_path": "COMMIT_RULES.md",
        "exists": True,
        "content": content,
    }


def _repo_file_status(repo_path: str, submodule_state: str | None = None) -> dict[str, Any]:
    target_repo = _resolve_repo_path(repo_path)
    proc = _git_command(target_repo, ["status", "--porcelain=v1", "--untracked-files=all"])
    if proc.returncode != 0:
        result: dict[str, Any] = {
            "repo_path": target_repo,
            "files": [],
            "has_changes": False,
            "errors": [
                {
                    "command": ["status", "--porcelain=v1", "--untracked-files=all"],
                    "stderr": proc.stderr,
                }
            ],
        }
        if submodule_state is not None:
            result["submodule_state"] = submodule_state
        return result

    files: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        if not line:
            continue
        if len(line) < 3:
            continue

        xy = line[:2]
        payload = line[3:]

        old_path: str | None = None
        path = payload
        if " -> " in payload:
            old_path, path = payload.split(" -> ", 1)

        index_status = xy[0]
        worktree_status = xy[1]

        entry: dict[str, Any] = {
            "path": path,
            "xy": xy,
            "index_status": index_status,
            "worktree_status": worktree_status,
            "staged": index_status not in {" ", "?", "!"},
            "unstaged": worktree_status not in {" ", "?", "!"},
            "untracked": xy == "??",
            "ignored": xy == "!!",
        }
        if old_path is not None:
            entry["old_path"] = old_path

        files.append(entry)

    result = {
        "repo_path": target_repo,
        "files": files,
        "has_changes": bool(files),
    }
    if submodule_state is not None:
        result["submodule_state"] = submodule_state
    return result


def _list_submodules(repo_path: str) -> list[dict[str, str]]:
    base_repo = _resolve_repo_path(repo_path)
    proc = _git_command(base_repo, ["submodule", "status", "--recursive"])
    if proc.returncode != 0:
        return []

    submodules: list[dict[str, str]] = []
    for raw_line in proc.stdout.splitlines():
        if not raw_line.strip():
            continue
        state = raw_line[:1]
        payload = raw_line[1:].strip()
        parts = payload.split()
        if len(parts) < 2:
            continue
        submodules.append({"path": os.path.join(base_repo, parts[1]), "state": state})
    return submodules


def _ahead_behind_counts(repo_path: str, base_ref: str, head_ref: str = "HEAD") -> tuple[int | None, int | None, str | None]:
    proc = _git_command(repo_path, ["rev-list", "--left-right", "--count", f"{base_ref}...{head_ref}"])
    if proc.returncode != 0:
        return None, None, proc.stderr

    parts = proc.stdout.strip().split()
    if len(parts) != 2:
        return None, None, "Unexpected output from rev-list --left-right --count."

    try:
        behind = int(parts[0])
        ahead = int(parts[1])
    except ValueError:
        return None, None, "Failed to parse ahead/behind counts."

    return behind, ahead, None



def _repo_status(repo_path: str, submodule_state: str | None = None) -> dict[str, Any]:
    target_repo = _resolve_repo_path(repo_path)
    branch_proc = _git_command(target_repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    head_proc = _git_command(target_repo, ["rev-parse", "HEAD"])
    unstaged_proc = _git_command(target_repo, ["diff", "--no-color", "-U0"])
    staged_proc = _git_command(target_repo, ["diff", "--cached", "--no-color", "-U0"])

    errors: list[dict[str, Any]] = []
    if branch_proc.returncode != 0:
        errors.append(
            {
                "command": ["rev-parse", "--abbrev-ref", "HEAD"],
                "stderr": branch_proc.stderr,
            }
        )
    if head_proc.returncode != 0:
        errors.append(
            {
                "command": ["rev-parse", "HEAD"],
                "stderr": head_proc.stderr,
            }
        )
    if unstaged_proc.returncode != 0:
        errors.append(
            {
                "command": ["diff", "--no-color", "-U0"],
                "stderr": unstaged_proc.stderr,
            }
        )
    if staged_proc.returncode != 0:
        errors.append(
            {
                "command": ["diff", "--cached", "--no-color", "-U0"],
                "stderr": staged_proc.stderr,
            }
        )

    unstaged_rendered, unstaged_delta_err = _render_diff_with_delta(unstaged_proc.stdout)
    staged_rendered, staged_delta_err = _render_diff_with_delta(staged_proc.stdout)

    if unstaged_delta_err:
        errors.append(
            {
                "command": ["delta", "-n", "--hunk-header-style=omit"],
                "stderr": unstaged_delta_err,
                "context": "unstaged_diff",
            }
        )
    if staged_delta_err:
        errors.append(
            {
                "command": ["delta", "-n", "--hunk-header-style=omit"],
                "stderr": staged_delta_err,
                "context": "staged_diff",
            }
        )

    branch_name = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
    detached = branch_name == "HEAD"

    has_unstaged_changes = bool(unstaged_proc.stdout.strip())
    has_staged_changes = bool(staged_proc.stdout.strip())

    upstream_ref: str | None = None
    comparison_ref: str | None = None
    comparison_ref_kind: str | None = None
    behind = 0
    ahead = 0

    upstream_proc = _git_command(repo_path, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"])
    if upstream_proc.returncode == 0:
        upstream_ref = upstream_proc.stdout.strip()
        comparison_ref = upstream_ref
        comparison_ref_kind = "upstream"
    elif not detached and branch_name:
        fallback_remote_ref = f"origin/{branch_name}"
        fallback_check = _git_command(repo_path, ["show-ref", "--verify", "--quiet", f"refs/remotes/{fallback_remote_ref}"])
        if fallback_check.returncode == 0:
            comparison_ref = fallback_remote_ref
            comparison_ref_kind = "origin_fallback"

    if comparison_ref:
        behind_count, ahead_count, compare_err = _ahead_behind_counts(repo_path, comparison_ref)
        if compare_err:
            errors.append(
                {
                    "command": ["rev-list", "--left-right", "--count", f"{comparison_ref}...HEAD"],
                    "stderr": compare_err,
                }
            )
        else:
            behind = behind_count or 0
            ahead = ahead_count or 0

    result: dict[str, Any] = {
        "repo_path": target_repo,
        "branch": None if detached or not branch_name else branch_name,
        "detached": detached,
        "head_sha": head_proc.stdout.strip() if head_proc.returncode == 0 else None,
        "upstream": upstream_ref,
        "comparison_ref": comparison_ref,
        "comparison_ref_kind": comparison_ref_kind,
        "behind_count": behind,
        "ahead_count": ahead,
        "needs_update": behind > 0,
        "diverged": behind > 0 and ahead > 0,
        "unstaged_diff": unstaged_rendered,
        "staged_diff": staged_rendered,
        "has_unstaged_changes": has_unstaged_changes,
        "has_staged_changes": has_staged_changes,
        "is_clean": not has_unstaged_changes and not has_staged_changes,
    }
    if submodule_state is not None:
        result["submodule_state"] = submodule_state
    if errors:
        result["errors"] = errors
    return result


@mcp.resource("gitdiff://context")
async def git_diff_context() -> dict:
    """Return staged/unstaged git diff context for the superproject and all submodules. The diffs are formatted using delta. The left column is the old file, and the right column is the staged new file. Keep this in mind to figure out in which direction the changes are aplied."""
    repos = [_repo_status(".")]
    for submodule in _list_submodules("."):
        repos.append(_repo_status(submodule["path"], submodule["state"]))

    return {
        "status": "ok",
        "repos": repos,
    }


@mcp.resource("git://commit_rules")
async def git_commit_rules() -> dict:
    """Return repository commit rules from COMMIT_RULES.md if present."""
    return _read_commit_rules(".")


@mcp.resource("git://status")
async def git_status_context() -> dict:
    """Return porcelain git status entries for all files in the superproject and all submodules."""
    repos = [_repo_file_status(".")]
    for submodule in _list_submodules("."):
        repos.append(_repo_file_status(submodule["path"], submodule["state"]))

    return {
        "status": "ok",
        "repos": repos,
    }

@mcp.tool()
async def setup_agent_submission_remote(repo_path: str = ".") -> dict[str, Any]:
    """Configure the named remote used to fetch this project's agent submissions."""
    import mcp_agent
    repo = _resolve_repo_path(repo_path)
    adapter = mcp_agent._remote_adapter()
    if adapter is None:
        return {"status": "error", "message": "Submission remote setup requires remote mode."}
    try:
        project_path = os.path.realpath(repo)
        remote_path = adapter.get_project_repository(project_path)
        if not remote_path.startswith("/") or os.path.basename(remote_path) != "root":
            return {"status": "error", "message": "Remote project repository path is not an absolute root-layout path."}
        project_mirror_dir = os.path.dirname(remote_path)
        expected_refspec = "+refs/agent-submissions/*:refs/remotes/tgit-submissions/agent-submissions/*"

        def configure(target_repo: str, expected_url: str) -> dict[str, Any] | None:
            existing = _git_command(target_repo, ["remote", "get-url", SUBMISSION_REMOTE_NAME])
            if existing.returncode != 0:
                remotes = _git_command(target_repo, ["remote"])
                if remotes.returncode != 0:
                    return {"status": "error", "message": "Failed to inspect Git remotes.", "stderr": remotes.stderr}
                if SUBMISSION_REMOTE_NAME in remotes.stdout.split():
                    return {"status": "error", "message": f"Remote {SUBMISSION_REMOTE_NAME!r} exists but its URL could not be read; refusing to overwrite it.", "stderr": existing.stderr}
                added = _git_command(target_repo, ["remote", "add", SUBMISSION_REMOTE_NAME, expected_url])
                if added.returncode:
                    return {"status": "error", "message": "Failed to configure submission remote.", "stderr": added.stderr}
                current_url, current_refspecs = expected_url, []
            else:
                current_url = existing.stdout.strip()
                refspecs = _git_command(target_repo, ["config", "--get-all", f"remote.{SUBMISSION_REMOTE_NAME}.fetch"])
                current_refspecs = refspecs.stdout.splitlines() if refspecs.returncode == 0 else []
                if current_url != expected_url:
                    return {"status": "error", "message": f"Remote {SUBMISSION_REMOTE_NAME!r} already points to a different repository; refusing to overwrite it.", "existing_url": current_url, "expected_url": expected_url}
                if current_refspecs and current_refspecs != [expected_refspec]:
                    return {"status": "error", "message": f"Remote {SUBMISSION_REMOTE_NAME!r} has conflicting fetch refspecs; refusing to overwrite them.", "refspecs": current_refspecs}
            configured = _git_command(target_repo, ["config", "--replace-all", f"remote.{SUBMISSION_REMOTE_NAME}.fetch", expected_refspec])
            if configured.returncode:
                return {"status": "error", "message": "Failed to configure submission refspec.", "stderr": configured.stderr}
            return None

        # Validate the pinned tree and recursive mappings before any remote is changed.
        import remote_agent_adapter
        base = _git_command(repo, ["rev-parse", "--verify", "HEAD^{commit}"])
        if base.returncode:
            return {"status": "error", "message": "Failed to resolve project commit for submodule validation.", "stderr": base.stderr}
        try:
            validated_modules = remote_agent_adapter.validate_submodule_layout(repo, base.stdout.strip())
        except Exception as exc:
            return {"status": "error", "message": f"Invalid submodule layout: {exc}"}
        configured_error = configure(repo, f"{adapter.config.ssh_host}:{remote_path}")
        if configured_error:
            return configured_error
        for module_path, target_name, _checkout, _pinned in validated_modules:
            _key, module_path = line.split(None, 1)
            module_repo = os.path.join(repo, module_path)
            module_remote = os.path.join(project_mirror_dir, target_name)
            error = configure(module_repo, f"{adapter.config.ssh_host}:{module_remote}")
            if error:
                return error
        return {"status": "ok", "repo_path": repo, "remote": SUBMISSION_REMOTE_NAME, "url": f"{adapter.config.ssh_host}:{remote_path}", "submodules_configured": len(validated_modules)}

    except Exception as exc:
        return {"status": "error", "message": str(exc)}


@mcp.tool()
async def merge_agent_submission(agent_id: str, version: int = 1, repo_path: str = ".") -> dict[str, Any]:
    """Fetch and merge an immutable submitted agent revision from the configured reference repository."""
    import asyncio
    import mcp_agent
    if not isinstance(agent_id, str) or not agent_id.strip() or type(version) is not int or version < 1:
        return {"status": "error", "message": "agent_id and positive version are required."}
    repo = _resolve_repo_path(repo_path)
    if _git_command(repo, ["status", "--porcelain=v1", "--untracked-files=all"]).stdout.strip():
        return {"status": "error", "message": "Repository must be clean before merging."}
    remote = mcp_agent._remote_adapter()
    try:
        if remote is None:
            # Local submissions live in the controller state and its project mirror;
            # never consult the deployment-only tgit-submissions remote in local mode.
            controller = mcp_agent._controller()
            agent = controller.store.get_metadata(agent_id)
            mirror = os.path.realpath(agent["project_mirror"])
            state_root = mcp_agent._STATE_ROOT
            identity = agent_id
            metadata_path = state_root / "submissions" / identity / f"v{version}.json"
            if metadata_path.is_symlink() or not metadata_path.is_file():
                return {"status": "error", "message": "Submission version metadata is missing."}
            import json
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict) or metadata.get("agent_id") != agent_id or metadata.get("version") != version:
                return {"status": "error", "message": "Submission version identity mismatch."}
            expected_head = metadata.get("commit_id")
            expected_ref = metadata.get("ref")
            expected_id = f"{agent_id}-v{version}"
            if expected_ref != f"refs/agent-submissions/{agent_id}/v{version}" or not isinstance(expected_head, str) or metadata.get("submission_id") != f"{agent_id}-v{version}":
                return {"status": "error", "message": "Submission identity/ref mismatch."}
            fetch = _git_command(repo, ["fetch", "--no-tags", mirror, f"{expected_ref}:refs/agent-submissions/{expected_id}"])
            if fetch.returncode:
                return {"status": "error", "message": "Failed to fetch submission ref from local mirror.", "stderr": fetch.stderr}
            head = _git_command(repo, ["rev-parse", "--verify", f"refs/agent-submissions/{expected_id}^{{commit}}"])
            if head.returncode or head.stdout.strip() != expected_head:
                return {"status": "error", "message": "Fetched submission head does not match metadata."}
            metadata["submitted_head"] = expected_head
        else:
            metadata = remote.get_submission(agent_id, version)
            expected_ref = metadata.get("ref")
        expected_id = f"{agent_id}-v{version}"
        if remote is not None:
            if metadata.get("submission_id") != expected_id or expected_ref != f"refs/agent-submissions/{agent_id}/v{version}":
                return {"status": "error", "message": "Submission identity/ref mismatch."}
            fetch = _git_command(repo, ["fetch", "--no-tags", SUBMISSION_REMOTE_NAME, f"{expected_ref}:refs/remotes/tgit-submissions/agent-submissions/{expected_id}"])
            if fetch.returncode:
                return {"status": "error", "message": "Failed to fetch submission ref.", "stderr": fetch.stderr}
            head = _git_command(repo, ["rev-parse", "--verify", f"refs/remotes/tgit-submissions/agent-submissions/{expected_id}^{{commit}}"])
            if head.returncode or head.stdout.strip() != metadata.get("submitted_head"):
                return {"status": "error", "message": "Fetched submission head does not match metadata."}
        merge = _git_command(repo, ["merge", "--no-edit", head.stdout.strip()])
        if merge.returncode:
            return {"status": "error", "message": "Merge conflict; recover with git merge --abort (or resolve and commit).", "stderr": merge.stderr, "stdout": merge.stdout, "merge_started": True}
        result = {"status": "ok", "repo_path": repo, "merged_head": head.stdout.strip()}
        outcomes = []
        async def lifecycle(source_id):
            try:
                if remote is None:
                    controller = mcp_agent._controller()
                    stop = await controller.stop_agent(source_id)
                    ack = await controller.acknowledge_submitted_patch_applied(source_id)
                else:
                    stop = await asyncio.to_thread(remote.stop, source_id)
                    ack = await mcp_agent.acknowledge_agent_patch_applied(source_id)
                return {"agent_id": source_id, "status": "ok", "stop": stop, "acknowledgement": ack}
            except Exception as exc:
                return {"agent_id": source_id, "status": "error", "message": str(exc)}
        outcomes.append(await lifecycle(agent_id))
        for source in metadata.get("derived_from", []):
            outcomes.append(await lifecycle(source["agent_id"]))
        try:
            # Maildir-only applied notice; deterministic identity makes retries safe.
            import mailbox, email.message, email.utils, hashlib
            import mcp_tgit_review
            paths = mcp_tgit_review.DEFAULT_PATHS
            cover_id = metadata.get("cover_letter_message_id") or metadata.get("message_id")
            if cover_id:
                notice_id = f"<applied.{hashlib.sha256(expected_id.encode()).hexdigest()}@tgit.local>"
                paths.mail_spool.mkdir(mode=0o700, parents=True, exist_ok=True)
                box = mailbox.Maildir(paths.mail_spool, create=True)
                try:
                    if not any(msg.get("Message-ID") == notice_id for _, msg in box.iteritems()):
                        msg = email.message.EmailMessage()
                        msg["From"] = "tgit-review <review@localhost>"
                        msg["To"] = "review@localhost"
                        msg["Date"] = email.utils.formatdate(localtime=True)
                        msg["Subject"] = f"Applied: {expected_id}"
                        msg["Message-ID"] = notice_id
                        msg["In-Reply-To"] = cover_id
                        msg["References"] = cover_id
                        msg.set_content(f"Submission {expected_id} was successfully merged into {repo}.\\n")
                        box.add(msg)
                finally:
                    box.close()
                result["applied_notice"] = {"status": "ok", "message_id": notice_id}
        except Exception as exc:
            result["applied_notice"] = {"status": "error", "message": str(exc)}
        result["agent_outcomes"] = outcomes
        return result
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


@mcp.tool()
async def apply_agent_patch(patch_path: str, repo_path: str = ".", agent_id: str | None = None) -> dict[str, Any]:
    """Apply a patch artifact as commits with git am -3.

    Requires a clean repository and an existing patch file. Empty messages in
    the mbox, such as format-patch cover letters, are dropped; non-empty patch
    failures remain errors and may leave a Git am session requiring recovery.
    Pass agent_id to acknowledge the submitted patch after application succeeds.
    The associated agent is stopped first when needed; without agent_id, no
    agent lifecycle or acknowledgement action is performed. If applying fails,
    no stop or acknowledgement is attempted.
    """
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {"status": "error", "message": "repo_path must be provided."}
    if not isinstance(patch_path, str) or not patch_path.strip():
        return {"status": "error", "message": "patch_path must be provided."}
    if agent_id is not None and (not isinstance(agent_id, str) or not agent_id):
        return {"status": "error", "message": "agent_id must be a non-empty agent identifier."}

    target_repo = _resolve_repo_path(repo_path)
    if not os.path.isfile(patch_path):
        return {"status": "error", "message": "Patch file does not exist or is not a regular file.", "patch_path": patch_path}

    status_proc = _git_command(target_repo, ["status", "--porcelain=v1", "--untracked-files=all"])
    if status_proc.returncode != 0:
        return {"status": "error", "message": "Failed to inspect repository status.", "stderr": status_proc.stderr, "repo_path": target_repo}
    if status_proc.stdout.strip():
        return {"status": "error", "message": "Repository must be clean before applying a patch.", "repo_path": target_repo}

    proc = _git_command(target_repo, ["am", "-3", "--empty=drop", os.path.abspath(patch_path)])
    if proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to apply patch with git am -3. The repository may be in an am session; use git am --abort to recover.",
            "stderr": proc.stderr,
            "stdout": proc.stdout,
            "repo_path": target_repo,
            "patch_path": patch_path,
        }
    result = {"status": "ok", "repo_path": target_repo, "patch_path": patch_path, "stdout": proc.stdout}
    if agent_id is not None:
        try:
            import asyncio
            import mcp_agent
            remote = mcp_agent._remote_adapter()
            if remote is not None:
                result["agent_stop"] = await asyncio.to_thread(remote.stop, agent_id)
            else:
                result["agent_stop"] = await mcp_agent.stop_agent(agent_id)
            result["patch_acknowledgement"] = await mcp_agent.acknowledge_agent_patch_applied(agent_id)
        except Exception as err:
            result["patch_acknowledgement"] = {"status": "error", "message": str(err)}
    return result


@mcp.tool()
def stage_lines(
    path: str,
    old_line_numbers: list[int],
    new_line_numbers: list[int],
    repo_path: str,
) -> dict[str, Any]:
    """Stage selected changed lines from one file using git apply --cached. Requires path, old_line_numbers/new_line_numbers, and repo_path; old_line_numbers refer to removed lines and new_line_numbers to added lines in the unstaged diff. For submodules, set repo_path to the submodule root and use a path relative to that submodule."""
    if not path:
        return {"status": "error", "message": "Path must be provided."}
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {"status": "error", "message": "repo_path must be provided."}

    selected_old_lines, selected_new_lines, selection_error = normalize_selected_line_numbers(
        old_line_numbers,
        new_line_numbers,
    )
    if selection_error:
        return {
            "status": "error",
            "message": selection_error,
        }

    diff_proc = _git_command(repo_path, ["diff", "--no-color", "-U0", "--", path])
    if diff_proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to read git diff.",
            "stderr": diff_proc.stderr,
            "repo_path": repo_path,
        }

    patch = build_selected_patch(diff_proc.stdout, selected_old_lines, selected_new_lines)
    if not patch:
        return {
            "status": "ok",
            "message": "No matching changed lines found to stage.",
            "repo_path": repo_path,
            "path": path,
            "staged_old_lines": [],
            "staged_new_lines": [],
        }

    apply_proc = subprocess.run(
        ["git", "-C", repo_path, "apply", "--cached", "--unidiff-zero", "-"],
        input=patch,
        capture_output=True,
        text=True,
        check=False,
    )

    if apply_proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to apply patch to index.",
            "stderr": apply_proc.stderr,
            "repo_path": repo_path,
            "path": path,
        }

    return {
        "status": "ok",
        "repo_path": repo_path,
        "path": path,
        "staged_old_lines": sorted(selected_old_lines),
        "staged_new_lines": sorted(selected_new_lines),
    }


@mcp.tool()
def unstage_lines(
    path: str,
    old_line_numbers: list[int],
    new_line_numbers: list[int],
    repo_path: str,
) -> dict[str, Any]:
    """Unstage selected staged lines from one file using reverse git apply --cached. Requires path, old_line_numbers/new_line_numbers, and repo_path; old_line_numbers refer to removed lines and new_line_numbers to added lines in the staged diff. For submodules, set repo_path to the submodule root and use a path relative to that submodule."""
    if not path:
        return {"status": "error", "message": "Path must be provided."}
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {"status": "error", "message": "repo_path must be provided."}

    selected_old_lines, selected_new_lines, selection_error = normalize_selected_line_numbers(
        old_line_numbers,
        new_line_numbers,
    )
    if selection_error:
        return {
            "status": "error",
            "message": selection_error,
        }

    diff_proc = _git_command(repo_path, ["diff", "--cached", "--no-color", "-U0", "--", path])
    if diff_proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to read staged git diff.",
            "stderr": diff_proc.stderr,
            "repo_path": repo_path,
        }

    patch = build_selected_patch(diff_proc.stdout, selected_old_lines, selected_new_lines)
    if not patch:
        return {
            "status": "ok",
            "message": "No matching staged lines found to unstage.",

            "path": path,
            "unstaged_old_lines": [],
            "unstaged_new_lines": [],
        }

    apply_proc = subprocess.run(
        ["git", "-C", repo_path, "apply", "-R", "--cached", "--unidiff-zero", "-"],
        input=patch,
        capture_output=True,
        text=True,
        check=False,
    )
    if apply_proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to unstage patch from index.",
            "stderr": apply_proc.stderr,
            "repo_path": repo_path,
            "path": path,
        }

    return {
        "status": "ok",
        "repo_path": repo_path,
        "path": path,
        "unstaged_old_lines": sorted(selected_old_lines),
        "unstaged_new_lines": sorted(selected_new_lines),
    }


@mcp.tool()
def stage_files(paths: list[str], repo_path: str) -> dict[str, Any]:
    """Stage entire files using git add for a provided list of file paths. Provide both required parameters: paths and repo_path. For submodules, run this tool with repo_path set to the submodule root and paths relative to that submodule."""
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {"status": "error", "message": "repo_path must be provided."}

    selected_paths = [p for p in paths if isinstance(p, str) and p.strip()]
    if not selected_paths:
        return {"status": "error", "message": "At least one file path must be provided."}

    proc = _git_command(repo_path, ["add", "--", *selected_paths])
    if proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to stage files.",
            "stderr": proc.stderr,
            "stdout": proc.stdout,
            "repo_path": repo_path,
            "paths": selected_paths,
        }

    return {
        "status": "ok",
        "message": "Files staged.",
        "repo_path": repo_path,
        "paths": selected_paths,
    }


@mcp.tool()
def unstage_files(paths: list[str], repo_path: str) -> dict[str, Any]:
    """Unstage entire files using git restore --staged for a provided list of file paths. Provide both required parameters: paths and repo_path. For submodules, run this tool with repo_path set to the submodule root and paths relative to that submodule."""
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {"status": "error", "message": "repo_path must be provided."}

    selected_paths = [p for p in paths if isinstance(p, str) and p.strip()]
    if not selected_paths:
        return {"status": "error", "message": "At least one file path must be provided."}

    proc = _git_command(repo_path, ["restore", "--staged", "--", *selected_paths])
    if proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to unstage files.",
            "stderr": proc.stderr,
            "stdout": proc.stdout,
            "repo_path": repo_path,
            "paths": selected_paths,
        }

    return {
        "status": "ok",
        "message": "Files unstaged.",
        "repo_path": repo_path,
        "paths": selected_paths,
    }


@mcp.tool()
def fetch_remote(
    remote: str = "origin",
    repo_path: str = ".",
    prune: bool = False,
    tags: bool = False,
    recursive: bool = True,
) -> dict[str, Any]:
    """Fetch updates from a git remote. Defaults to remote='origin' and recursive submodule fetching enabled; set prune=True to remove stale remote-tracking refs and tags=True to fetch tags. Use repo_path to target either the superproject or a submodule root."""
    clean_remote = remote.strip() if isinstance(remote, str) else ""
    if not clean_remote:
        return {"status": "error", "message": "Remote name must be provided."}

    remote_check = _git_command(repo_path, ["remote", "get-url", clean_remote])
    if remote_check.returncode != 0:
        return {
            "status": "error",
            "message": "Remote does not exist.",
            "repo_path": repo_path,
            "remote": clean_remote,
            "stderr": remote_check.stderr,
        }

    cmd = ["fetch"]
    if prune:
        cmd.append("--prune")
    if tags:
        cmd.append("--tags")
    if recursive:
        cmd.append("--recurse-submodules")
    cmd.append(clean_remote)

    fetch_proc = _git_command(repo_path, cmd)
    if fetch_proc.returncode != 0:
        return {
            "status": "error",
            "message": "git fetch failed.",
            "stdout": fetch_proc.stdout,
            "stderr": fetch_proc.stderr,
            "repo_path": repo_path,
            "remote": clean_remote,
            "command": cmd,
        }

    return {
        "status": "ok",
        "message": "Fetch completed.",
        "repo_path": repo_path,
        "remote": clean_remote,
        "command": cmd,
        "stdout": fetch_proc.stdout,
        "stderr": fetch_proc.stderr,
    }


@mcp.tool()
def push_to_remote(
    remote: str = "origin",
    branch: str | None = None,
    repo_path: str = ".",
    set_upstream: bool = False,
    force_with_lease: bool = False,
) -> dict[str, Any]:
    """Push the current or a specified branch to a remote. If branch is omitted, the current branch is used; pushing is refused on detached HEAD unless branch is provided. Optional set_upstream adds -u and force_with_lease adds --force-with-lease."""
    clean_remote = remote.strip() if isinstance(remote, str) else ""
    if not clean_remote:
        return {"status": "error", "message": "Remote name must be provided."}
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {"status": "error", "message": "repo_path must be provided."}

    remote_check = _git_command(repo_path, ["remote", "get-url", clean_remote])
    if remote_check.returncode != 0:
        return {
            "status": "error",
            "message": "Remote does not exist.",
            "repo_path": repo_path,
            "remote": clean_remote,
            "stderr": remote_check.stderr,
        }

    target_branch = branch.strip() if isinstance(branch, str) and branch.strip() else ""
    if not target_branch:
        branch_proc = _git_command(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
        if branch_proc.returncode != 0:
            return {
                "status": "error",
                "message": "Failed to inspect current branch.",
                "repo_path": repo_path,
                "stderr": branch_proc.stderr,
            }
        target_branch = branch_proc.stdout.strip()
        if target_branch == "HEAD":
            return {
                "status": "error",
                "message": "Cannot push while HEAD is detached. Specify a branch.",
                "repo_path": repo_path,
            }

    cmd = ["push"]
    if set_upstream:
        cmd.append("-u")
    if force_with_lease:
        cmd.append("--force-with-lease")
    cmd.extend([clean_remote, target_branch])

    push_proc = _git_command(repo_path, cmd)
    if push_proc.returncode != 0:
        return {
            "status": "error",
            "message": "git push failed.",
            "repo_path": repo_path,
            "remote": clean_remote,
            "branch": target_branch,
            "command": cmd,
            "stdout": push_proc.stdout,
            "stderr": push_proc.stderr,
        }

    return {
        "status": "ok",
        "message": "Push completed.",
        "repo_path": repo_path,
        "remote": clean_remote,
        "branch": target_branch,
        "command": cmd,
        "stdout": push_proc.stdout,
        "stderr": push_proc.stderr,
    }


@mcp.tool()
def rebase_onto(
    target_ref: str = "main",
    repo_path: str = ".",
) -> dict[str, Any]:
    """Rebase the current branch onto a target ref. Requires a clean working tree and a valid target ref; detached HEAD is rejected. If conflicts are detected, the tool aborts the rebase automatically and returns conflict details."""
    clean_target_ref = target_ref.strip() if isinstance(target_ref, str) else ""
    if not clean_target_ref:
        return {"status": "error", "message": "Target ref must be provided."}

    branch_proc = _git_command(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
    if branch_proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to inspect current branch.",
            "stderr": branch_proc.stderr,
            "repo_path": repo_path,
        }
    current_branch = branch_proc.stdout.strip()
    if current_branch == "HEAD":
        return {
            "status": "error",
            "message": "Cannot rebase while HEAD is detached.",
            "repo_path": repo_path,
        }

    changes_proc = _git_command(repo_path, ["status", "--porcelain"])
    if changes_proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to inspect working tree state.",
            "stderr": changes_proc.stderr,
            "repo_path": repo_path,
        }
    if changes_proc.stdout.strip():
        return {
            "status": "error",
            "message": "Working tree is not clean. Commit or stash changes before rebasing.",
            "repo_path": repo_path,
        }

    target_check = _git_command(repo_path, ["rev-parse", "--verify", f"{clean_target_ref}^{{commit}}"])
    if target_check.returncode != 0:
        return {
            "status": "error",
            "message": "Target ref does not exist.",
            "repo_path": repo_path,
            "target_ref": clean_target_ref,
            "stderr": target_check.stderr,
        }

    rebase_proc = _git_command(repo_path, ["rebase", clean_target_ref])
    if rebase_proc.returncode == 0:
        return {
            "status": "ok",
            "message": "Rebase completed.",
            "repo_path": repo_path,
            "target_ref": clean_target_ref,
            "branch": current_branch,
            "stdout": rebase_proc.stdout,
            "stderr": rebase_proc.stderr,
        }

    conflicts_proc = _git_command(repo_path, ["diff", "--name-only", "--diff-filter=U"])
    has_conflicts = conflicts_proc.returncode == 0 and bool(conflicts_proc.stdout.strip())

    if has_conflicts:
        abort_proc = _git_command(repo_path, ["rebase", "--abort"])
        if abort_proc.returncode != 0:
            return {
                "status": "error",
                "message": "Rebase failed with conflicts and abort also failed.",
                "repo_path": repo_path,
                "target_ref": clean_target_ref,
                "branch": current_branch,
                "rebase_stdout": rebase_proc.stdout,
                "rebase_stderr": rebase_proc.stderr,
                "abort_stdout": abort_proc.stdout,
                "abort_stderr": abort_proc.stderr,
            }
        return {
            "status": "error",
            "message": "Rebase encountered conflicts and was aborted automatically.",
            "repo_path": repo_path,
            "target_ref": clean_target_ref,
            "branch": current_branch,
            "rebase_stdout": rebase_proc.stdout,
            "rebase_stderr": rebase_proc.stderr,
            "abort_stdout": abort_proc.stdout,
            "abort_stderr": abort_proc.stderr,
        }

    return {
        "status": "error",
        "message": "Rebase failed.",
        "repo_path": repo_path,
        "target_ref": clean_target_ref,
        "branch": current_branch,
        "stdout": rebase_proc.stdout,
        "stderr": rebase_proc.stderr,
    }


@mcp.tool()
def stash_changes(message: str = "", include_untracked: bool = False, repo_path: str = ".") -> dict[str, Any]:
    """Stash local changes using git stash push. If there are no local changes, this returns success with a no-op message. Set include_untracked=True to include untracked files and provide message to label the stash entry."""
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {"status": "error", "message": "repo_path must be provided."}

    has_changes = _git_command(repo_path, ["status", "--porcelain"])
    if has_changes.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to inspect working tree state.",
            "stderr": has_changes.stderr,
            "repo_path": repo_path,
        }
    if not has_changes.stdout.strip():
        return {"status": "ok", "message": "No local changes to stash.", "repo_path": repo_path}

    cmd = ["stash", "push"]
    if include_untracked:
        cmd.append("--include-untracked")
    if message and message.strip():
        cmd.extend(["-m", message.strip()])

    stash_proc = _git_command(repo_path, cmd)
    if stash_proc.returncode != 0:
        return {
            "status": "error",
            "message": "git stash failed.",
            "stdout": stash_proc.stdout,
            "stderr": stash_proc.stderr,
            "repo_path": repo_path,
        }

    return {
        "status": "ok",
        "message": "Changes stashed.",
        "repo_path": repo_path,
        "stdout": stash_proc.stdout,
        "stderr": stash_proc.stderr,
    }


@mcp.tool()
def unstash_changes(stash_ref: str = "stash@{0}", repo_path: str = ".", pop: bool = True) -> dict[str, Any]:
    """Apply stashed changes from a stash ref. Defaults to stash_ref='stash@{0}' and pop=True, which drops the stash on success; set pop=False to keep it. Returns an error if no stash entries exist or if git stash apply/pop fails."""
    clean_stash_ref = stash_ref.strip() if isinstance(stash_ref, str) and stash_ref.strip() else "stash@{0}"

    stash_check = _git_command(repo_path, ["stash", "list"])
    if stash_check.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to inspect stash list.",
            "stderr": stash_check.stderr,
            "repo_path": repo_path,
        }
    if not stash_check.stdout.strip():
        return {
            "status": "error",
            "message": "No stashes available.",
            "repo_path": repo_path,
        }

    action = "pop" if pop else "apply"
    unstash_proc = _git_command(repo_path, ["stash", action, clean_stash_ref])
    if unstash_proc.returncode != 0:
        return {
            "status": "error",
            "message": f"git stash {action} failed.",
            "stdout": unstash_proc.stdout,
            "stderr": unstash_proc.stderr,
            "repo_path": repo_path,
            "stash_ref": clean_stash_ref,
            "action": action,
        }

    return {
        "status": "ok",
        "message": f"Stash {clean_stash_ref} {action} succeeded.",
        "repo_path": repo_path,
        "stash_ref": clean_stash_ref,
        "action": action,
        "stdout": unstash_proc.stdout,
        "stderr": unstash_proc.stderr,
    }


@mcp.tool()
def commit_staged(message: str, repo_path: str = ".") -> dict[str, Any]:
    """Commit currently staged changes using git commit. Requires message and repo_path, and returns an error when nothing is staged. Commits are created with signoff enabled (-s)."""
    if not message or not message.strip():
        return {"status": "error", "message": "Commit message must be provided."}
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {"status": "error", "message": "repo_path must be provided."}

    has_staged = _git_command(repo_path, ["diff", "--cached", "--quiet"])
    if has_staged.returncode == 0:
        return {"status": "error", "message": "No staged changes to commit.", "repo_path": repo_path}
    if has_staged.returncode not in (0, 1):
        return {
            "status": "error",
            "message": "Failed to inspect staged changes.",
            "stderr": has_staged.stderr,
            "repo_path": repo_path,
        }

    commit_proc = _git_command(repo_path, ["commit", "-s", "-m", message.strip()])
    if commit_proc.returncode != 0:
        return {
            "status": "error",
            "message": "git commit failed.",
            "stdout": commit_proc.stdout,
            "stderr": commit_proc.stderr,
            "repo_path": repo_path,
        }

    return {
        "status": "ok",
        "message": "Commit created.",
        "repo_path": repo_path,
        "stdout": commit_proc.stdout,
        "stderr": commit_proc.stderr,
    }


@mcp.tool()
def amend_commit(message: str, repo_path: str = ".") -> dict[str, Any]:
    """Amend the current commit using the supplied message and any staged changes.

    The message is passed directly to Git, so no editor is opened. Staged
    changes are included when present; with no staged changes, this only updates
    the current commit message. The commit is created with signoff enabled (-s),
    matching ``commit_staged``.
    """
    if not isinstance(message, str) or not message.strip():
        return {"status": "error", "message": "Commit message must be provided."}
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {"status": "error", "message": "repo_path must be provided."}

    head_check = _git_command(repo_path, ["rev-parse", "--verify", "HEAD^{commit}"])
    if head_check.returncode != 0:
        return {
            "status": "error",
            "message": "Cannot amend because HEAD does not resolve to a commit.",
            "stderr": head_check.stderr,
            "repo_path": repo_path,
        }

    amend_proc = _git_command(repo_path, ["commit", "--amend", "-s", "-m", message.strip()])
    if amend_proc.returncode != 0:
        return {
            "status": "error",
            "message": "git commit --amend failed.",
            "stdout": amend_proc.stdout,
            "stderr": amend_proc.stderr,
            "repo_path": repo_path,
        }

    return {
        "status": "ok",
        "message": "Commit amended.",
        "repo_path": repo_path,
        "stdout": amend_proc.stdout,
        "stderr": amend_proc.stderr,
    }


@mcp.tool()
def rebase_log(
    base_ref: str = "main",
    repo_path: str = ".",
) -> dict[str, Any]:
    """Return git log -p from base_ref (exclusive) to HEAD (inclusive), ordered oldest->newest for interactive rebase planning. Defaults to base_ref='main' and validates both base_ref and HEAD before reading patches. Includes commit_count and the full patch log in the response."""
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {"status": "error", "message": "repo_path must be provided."}

    clean_base_ref = base_ref.strip() if isinstance(base_ref, str) else ""
    if not clean_base_ref:
        return {"status": "error", "message": "base_ref must be provided."}

    base_check = _git_command(repo_path, ["rev-parse", "--verify", f"{clean_base_ref}^{{commit}}"])
    if base_check.returncode != 0:
        return {
            "status": "error",
            "message": "Base ref does not exist.",
            "repo_path": repo_path,
            "base_ref": clean_base_ref,
            "stderr": base_check.stderr,
        }

    head_check = _git_command(repo_path, ["rev-parse", "--verify", "HEAD^{commit}"])
    if head_check.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to resolve HEAD commit.",
            "repo_path": repo_path,
            "stderr": head_check.stderr,
        }

    rev_list_proc = _git_command(repo_path, ["rev-list", "--count", f"{clean_base_ref}..HEAD"])
    if rev_list_proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to compute commit range.",
            "repo_path": repo_path,
            "base_ref": clean_base_ref,
            "stderr": rev_list_proc.stderr,
        }

    try:
        commit_count = int(rev_list_proc.stdout.strip() or "0")
    except ValueError:
        commit_count = 0

    range_spec = f"{clean_base_ref}..HEAD"
    log_proc = _git_command(
        repo_path,
        ["log", "--reverse", "-p", "--no-color", "--no-ext-diff", "--submodule=short", range_spec],
    )
    if log_proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to read git log patch range.",
            "repo_path": repo_path,
            "base_ref": clean_base_ref,
            "range": range_spec,
            "stderr": log_proc.stderr,
            "stdout": log_proc.stdout,
        }

    return {
        "status": "ok",
        "repo_path": repo_path,
        "base_ref": clean_base_ref,
        "range": range_spec,
        "commit_count": commit_count,
        "log": log_proc.stdout,
    }


@mcp.tool()
def create_feature_branch(
    branch_name: str,
    repo_path: str,
    from_ref: str = "HEAD",
) -> dict[str, Any]:
    """Create and switch to a new feature branch in the target repository. Requires branch_name and repo_path; from_ref defaults to HEAD. Rejects existing branch names and reserved default names (main/master), and returns the previous branch on success."""
    clean_branch_name = branch_name.strip() if isinstance(branch_name, str) else ""
    if not clean_branch_name:
        return {"status": "error", "message": "Branch name must be provided."}
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {"status": "error", "message": "repo_path must be provided."}
    if clean_branch_name in {"main", "master"}:
        return {
            "status": "error",
            "message": "Refusing to create or switch to reserved default branch name.",
            "repo_path": repo_path,
            "branch": clean_branch_name,
        }
    current_branch_proc = _git_command(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
    if current_branch_proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to inspect current branch.",
            "stderr": current_branch_proc.stderr,
            "repo_path": repo_path,
        }
    current_branch = current_branch_proc.stdout.strip()
    check_proc = _git_command(repo_path, ["show-ref", "--verify", "--quiet", f"refs/heads/{clean_branch_name}"])
    if check_proc.returncode == 0:
        return {
            "status": "error",
            "message": "Branch already exists.",
            "repo_path": repo_path,
            "branch": clean_branch_name,
            "current_branch": current_branch,
        }
    if check_proc.returncode not in (0, 1):
        return {
            "status": "error",
            "message": "Failed to check if branch exists.",
            "stderr": check_proc.stderr,
            "repo_path": repo_path,
            "branch": clean_branch_name,
        }
    target_ref = from_ref.strip() if isinstance(from_ref, str) and from_ref.strip() else "HEAD"
    create_proc = _git_command(repo_path, ["switch", "-c", clean_branch_name, target_ref])
    if create_proc.returncode != 0:
        return {
            "status": "error",
            "message": "Failed to create feature branch.",
            "stdout": create_proc.stdout,
            "stderr": create_proc.stderr,
            "repo_path": repo_path,
            "branch": clean_branch_name,
            "from_ref": target_ref,
        }
    return {
        "status": "ok",
        "message": "Feature branch created and checked out.",
        "repo_path": repo_path,
        "branch": clean_branch_name,
        "from_ref": target_ref,
        "previous_branch": current_branch,
        "stdout": create_proc.stdout,
        "stderr": create_proc.stderr,
    }

if __name__ == "__main__":
    mcp.run()
