# Multi-repository submodule submissions: implementation plan

## Goal and boundaries

Allow one agent submission to publish a root repository commit and independently reviewable commits for initialized, recursively nested Git submodules. Validate the uploaded tree against its pinned Git metadata and the documented sibling-relative mapping (`.gitmodules` URL `../<safe-name>` maps to a managed bare mirror at `<project>/<safe-name>`). Keep this a batch of repository-local submissions: do not synthesize a superproject commit, rewrite gitlinks, fetch arbitrary URLs, or implicitly integrate any commit. Root-only requests and existing single-repository behavior remain compatible.

Each work package below should be a separate patch/PR with its own focused tests. Avoid mixing schema, security, publication, and operator UX changes.

## Shared data and invariants

Agent status metadata gains a `repositories` array, derived exclusively by the trusted upload/start path. Each element records `mount_path` (relative path from uploaded root; `.` for root), `base_commit` (full pinned commit ID), and `mirror_path` (absolute managed bare-repository path, null only for non-remote/local agents). Root is always first. Submodule `mount_path` is the recursive checkout path (for example `vendor/lib/nested`); `mirror_path` is resolved from the project’s managed directory plus the sibling target, never accepted from a caller. Require unique normalized mount paths and unique mirror targets, safe `.gitmodules` paths, exact sibling-relative URLs, a matching gitlink at the recorded base, and initialized checkout at the pinned commit. Apply existing nesting/count bounds recursively. This registered array is authoritative for later batch targeting; request entries select a registered mount path and provide a head only, not paths, mirrors, or bases.

A batch is ordered root first, then deterministic mount-path order. Every target’s head must resolve in that repository and differ from its recorded base. Validate the whole batch before publishing anything. Repeated batch publication must not overwrite an occupied per-repository version/ref. Results and durable submission records identify mount path, base/head IDs, managed mirror, ref, and repository-local patch artifact.

## Work packages and dependencies

### 1. Upload topology validation and durable agent registration

**Purpose:** establish trusted repository identities once, at start, including recursive submodules. This package implements the required durable per-submodule agent metadata.

**Files/APIs:** `remote_agent_adapter.py` topology discovery and start request construction; `remote_agent_protocol.py` bounded start payload validation; `remote_agent_service.py` uploaded start handler; `agent_controller.py` persisted status metadata. Preserve internal-field trust boundaries: the service derives topology from uploaded checkout, `.gitmodules` at the registered root base, mirror registry, and gitlinks; it must not treat adapter/caller-provided paths as authority. Consider a private service/controller argument carrying already validated server-derived records.

**Tests:** fixtures with root, child, and grandchild repositories; assert status exposes root and each child’s full base commit, expected managed mirror, and relative mount path. Reject unsafe/absolute/traversal paths, non-sibling URLs, duplicate target, missing mapping/gitlink, uninitialized or wrong pinned checkout, symlinks, cycles/depth/count overflow, and mirror paths escaping the managed project directory. Verify status survives controller restart if persistence tests support it.

**Boundary:** no batch publication or changes to submission wire format.

### 2. Versioned batch request contract

**Depends on:** 1.

**Files/APIs:** `remote_agent_protocol.py` operation allowlist and strict `submit_patch` request validation; `schemas/remote-agent-request-v1.schema.json` only if compatible with the established schema policy (otherwise define a versioned contract and migration first); `remote_agent_adapter.py` submission helper. Add optional bounded `repositories` entries `{mount_path, head_commit}` and preserve legacy root-only request shape. Reject caller-provided base/mirror/path authority and duplicate mount paths.

**Tests:** protocol accept/reject matrices for legacy and batch forms, limits, malformed commit IDs, duplicate/unknown paths, and forbidden extra fields.

**Boundary:** protocol validates shape only; service performs registry and Git-object checks.

### 3. All-or-nothing validation and per-repository publication

**Depends on:** 1, 2.

**Files/APIs:** `remote_agent_service.py` registered-agent resolution and batch coordinator; `publish_submission`/submission storage in `remote_agent_service.py` (or extract a focused repository publication helper); Git invocation helpers as needed. Resolve each mount path only against durable `repositories` metadata. Resolve abbreviated/full heads in the corresponding agent repository. Validate every repository/base/head/mirror/ref/version before any ref or metadata write. Then publish repository-local refs and patch artifacts with isolated repository identities; retain each record’s source and target identity so retrieval cannot confuse root and child records.

**Tests:** successful root+child+grandchild batch, wrong base/head, unregistered path, unavailable commit, unsafe/missing mirror, duplicate/version collision, and a late invalid entry leaves all repositories’ refs and metadata untouched. Confirm root-only compatibility and distinct refs/artifacts per repository.

**Boundary:** no automatic integration and no implication that separate Git commits form an atomic cross-repository transaction. If a post-validation I/O failure occurs during writes, document/recover partial publication or add a staging/rollback mechanism before claiming atomic durability.

### 4. Retrieval, status and review presentation

**Depends on:** 3.

**Files/APIs:** `remote_agent_service.py` get-submission/status serialization; `remote_agent_adapter.py` result types; relevant mail/review serialization and operator docs. Expose each repository’s path, base/head, mirror identity, ref, and artifact separately while preserving existing root fields for old clients.

**Tests:** round-trip metadata and patch retrieval for multiple repositories; legacy records; reject cross-repository identity substitution; bound response sizes.

**Boundary:** presentation only; no applying patches.

### 5. Explicit per-repository integration

**Depends on:** 4; should be independently approved after review of 1–4.

**Files/APIs:** integration endpoint/controller helper and operator-facing CLI/MCP/API. Require explicit approval and repository selection (or an explicit whole-batch approval); use registered managed mirrors, verify target base and clean worktree, and report partial success distinctly. Never recursively update submodule gitlinks or commit the root automatically.

**Tests:** approval required, wrong repository/base rejected, clean/dirty target behavior, independent success/failure reporting, and no implicit integration on submission/retrieval.

**Boundary:** optional later feature, not required for publishing/reviewing repository-local patch series.

## Review gates

1. Review package 1 security/topology rules before protocol expansion.
2. Review package 2 compatibility and request bounds before service work.
3. Require package 3 no-side-effect-on-validation-failure tests; distinguish validation atomicity from filesystem/Git write atomicity.
4. Keep integration (package 5) out of the publication patch series.
5. Run focused tests for each package, then the complete pytest suite; document migration behavior for persisted agents/submissions and old clients.
