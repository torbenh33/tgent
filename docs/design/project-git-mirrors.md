# Remote project synchronization

**Status:** implemented for remote agents.

## Goal and scope

For remote agents, make the project available on the remote host while keeping Git history separate from working-tree file transfer. Submodules are supported recursively only when every module satisfies the validated colocated-sibling workflow below.

Assume SSH access is already configured for Git and rsync. SSH setup and credential provisioning are out of scope.

## Project directory

Derive the remote project directory name from the local project directory path: normalize it, then replace path separators with underscores. For example, `/home/alice/work/widget` becomes `_home_alice_work_widget`. Store it beneath a configured remote project root. Use the same name for repeated syncs of that local directory.

Different local paths can map to the same name. Collision detection is best-effort: warn if a collision is detected, but do not add a disambiguator or reject the sync. If different project histories are pushed to the same bare repository, multiple root commits are acceptable. The name is a convenient mapping, not an authorization mechanism. The remote root and SSH destination are configured by the service; do not let project contents supply a remote command or destination.

## Sync workflow

For each remote-agent start or project sync:

1. Ensure the project-scoped directory exists beneath the configured projects root. Its layout is `<projects>/<project>/root` for the superproject bare repository and `<projects>/<project>/<module>` for each bare module mirror (module targets are sibling names). Ensure those bare repositories exist before pushing.
2. Push all local Git refs to the remote repository (force-updating corresponding refs so deleted/stale or moved refs are mirrored), and separately publish the captured base commit at `refs/agent-sync/<SHA>`. Capture the local `HEAD` SHA as the agent's base commit; do not rely on the remote repository's mutable `HEAD` or a shared moving ref. Concurrent pushes may update remote refs, but each agent must use the exact SHA it pushed.
3. Make the remote project repository available inside the agent sandbox as a read-only mount. Create the agent's private clone with `--no-checkout` and `git clone --reference` pointing at the mounted repository. Fetch all refs into a temporary namespace, transfer their object IDs to their original ref names with `git update-ref`, remove the temporary refs, and then check out the captured base-commit SHA. This avoids Git refusing to update a checked-out branch. The clone intentionally depends on the referenced repository for its Git objects; do not use `--dissociate`.
4. For a new start, transfer the local working tree into the agent work directory, excluding only `.git`. Do not use this file transfer to replace an existing agent's working tree during continuation.

For continuations, publish the source refs and retain the agent's recorded base-commit SHA rather than resolving `HEAD` again. Do not rsync/overlay source working-tree files into the agent's existing work directory. The agent can inspect the new source refs by fetching `origin`, then decide whether rebase or merge is appropriate; it must not integrate automatically when doing so risks losing work.

Use argument-vector subprocess calls with configured SSH destinations and fixed remote roots. Avoid shell interpolation of project paths. Preserve the existing behavior that an unsuccessful transfer does not result in a successful agent start.

Repeated syncs may push the latest `HEAD` and rsync the working tree again. This design does not require atomic promotion, transaction manifests, or crash reconciliation; an interrupted sync can be retried.

## Boundaries and limitations

- The remote bare repository is shared Git object storage and must be mounted read-only inside each agent sandbox. Each agent has its own writable clone/work directory, which intentionally depends on the shared repository because it was created with `git clone --reference`; do not dissociate the clone. The mirror must remain available for as long as those clones need its objects.
- Mirror and agent-work-directory lifecycle management, including cleanup and garbage collection, is out of scope. The mirror may be removed manually when space is needed; no automatic cleanup is required in this version.
- Rsync updates working-tree files only. It does not copy the source index or `.git` metadata into the agent work directory.
- The captured full commit SHA is the agent's base. Before start, the service pushes all superproject refs and explicitly pushes that exact base commit to `refs/agent-sync/<SHA>`; each module's refs and pinned commit receive the same treatment. These pushes must succeed before startup. The snapshot checks out that exact SHA, not remote `HEAD`. The superproject gitlinks pin module commits at their exact object IDs.
- For each gitlink, `.gitmodules` must have a corresponding section with both `path` and `url`. The URL must be exactly `../<module>` where `<module>` is a safe single component matching `[A-Za-z0-9._-]+`. The corresponding initialized checkout must be a real, non-symlink directory containing the pinned commit. URLs are not rewritten and arbitrary network URLs are never fetched. Gitlinks missing a `.gitmodules` mapping, invalid config entries, mismatched/unavailable checkouts, unavailable pinned commits, and dirty or untracked module contents are rejected.
- The walk is recursive. Each module path may be nested beneath its parent, but must be a safe relative path (no absolute path, backslash, empty, `.` or `..` component). Nesting deeper than 8 levels, more than 32 configured entries or gitlinks in any one repository, repeated sibling mirror targets, and revisiting the same repository/commit (cycle) fail closed. It is not general-purpose submodule URL support.
- New-start working-tree rsync copies ordinary superproject working files (including untracked files and deletions) but excludes `.git`. During snapshot creation, uploaded files overlay the pinned checkout. Initialized submodule paths are protected from the root overlay; each submodule's ordinary working files are overlaid separately, while nested gitlink paths are protected recursively. This transfers working-tree file contents, not a dirty submodule's Git history/index; in practice dirty or untracked submodule contents are rejected at synchronization validation. Root-project uncommitted changes can be present in the overlay but do not change the captured base commit or gitlinks.
- Failures to push refs/base commits, create/validate mirrors, parse or validate `.gitmodules`, locate clean module checkouts or pinned commits, populate submodules, or transfer/overlay files fail the sync/start rather than silently starting with an incomplete tree.
- This workflow is for remote-agent project synchronization; it does not define project registration, cross-agent commit publication/review, mirror backup/retention, or local-agent snapshots.

## Initial tests

1. A remote start publishes all local refs and the explicit base-SHA ref, seeds those refs into a reference clone without checked-out-branch update errors, checks out the exact base SHA, then rsyncs files while excluding `.git`.
2. Tracked edits, untracked files, and deletions in a new-start working tree are reflected according to the rsync options; continuations do not overwrite the existing agent worktree.
3. Concurrent pushes may move remote refs, but each start/continuation checks out its recorded base-commit SHA; a new sync transfers the current working tree again.
4. An interrupted push or rsync is reported as a failed sync; retrying performs the workflow again.
5. Project paths map consistently to remote directory names; unsupported or unsafe submodule layouts fail clearly.
