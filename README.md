# tgit-agent

## Documentation

- [User guides](docs/guides/README.md): installation and hands-on MCPHub setup.
- [Design documents](docs/design/README.md): architecture and technical proposals.

## JSON Schema definitions

Checked-in JSON Schema Draft 2020-12 definitions are in `schemas/`. `runtime-manifest-v1.schema.json` applies to the `manifest.json` written/read by `agent_sandbox.RuntimeManifest`; `agent-history-v1.schema.json` applies to the persisted `history.json` array (opaque message objects); `remote-agent-request-v1.schema.json` describes the documented common v1 remote request operations. Protocol schemas are versioned independently by `schema_version`; filenames carry the corresponding protocol version. The remote request schema is intentionally not a replacement for the complete operation allowlist in `remote_agent_protocol.validate_request`.

For migration/comparison, treat these definitions as the checked-in behavioral baseline. The naming convention is `<contract>-v<contract-version>.schema.json`; protocol contract versions track `schema_version`, while persisted data contracts are versioned in their filenames (not by adding a new field to stored JSON). See [`docs/design/json-schema-comparison.md`](docs/design/json-schema-comparison.md) for a practical Pydantic evaluation workflow. A separate evaluation should generate schemas from models and compare requiredness, constraints, and additional-property behavior against these files; resolve differences against observed runtime validation and fixtures before changing either contract. These files do not alter runtime validation.

`tgit-agent` provides Bubblewrap-isolated coding agents for Git projects, exposed through a FastMCP controller. The controller asks a configured language model to operate through tools in a worker sandbox; snapshots and submitted patch series let an operator review changes before integrating them. An optional remote-agent service can run the worker runtime on another host.

## Features

- Per-agent state, lifecycle and limits managed by `AgentController`.
- Local workers run in a Bubblewrap sandbox; project configuration is read by `agent_project.py`.
- MCP tools support Git workflows, test execution, package installation and related coding tasks. Installed MCP servers are discovered from the `tgit_agent.mcp_servers` entry-point group and still require operator allowlisting.
- Patch series can be exported for review rather than silently integrated.
- Optional remote deployment and versioned runtime preparation.

## Remote agent mail pump

In remote mode, the `mcp_agent` server starts a mail pump alongside its MCP loop. It polls every 30 seconds by default (`TGIT_AGENT_MAIL_PUMP_INTERVAL` changes the interval, minimum 5 seconds), performs the existing submission/event Maildir delivery, and atomically retains non-empty results in the agent state directory (`remote-agent-mail-results.json`). `fetch_pending_agent_mail` only drains queued results; it does not contact the remote service. Results are returned in poll order, bounded to the latest 100 batches, and failures remain visible in those results. The pump is process-lifetime, starts when the server starts, and stops on shutdown; pending queue results survive restart. Remote event acknowledgement remains after local Maildir insertion. Submission/event delivery remains idempotent through the existing review importer and Message-ID check.

## Authenticated virtual mail (Phase 4)

Agents can use the `mcp_mta` tool to post to controller-configured virtual destinations. This is not external transport: messages are inserted only into the configured list inbox, without outgoing Maildir copies or recipient fan-out. The controller derives sender identity from authenticated per-agent IPC. List destinations must explicitly allow agent IDs; the main agent may additionally use its own configured destination. Tool destination is explicit; `To` and `Cc` are display-only. Message-ID insertion is idempotent. Configure this only in trusted controller setup; agents cannot supply filesystem paths or alter allowlists. See [the workflow design](docs/design/internal-agent-mail-workflow.md#phase-4-authenticated-virtual-mail-posting).

## Standalone Maildir MUA MCP server

Install the package and run `tgit-mail-mua --maildir /path/to/Maildir` (or `python -m mcp_mua --maildir ...`) as a separate MCP server. The `--maildir` default is optional; each tool also accepts a `maildir` path that overrides it. A Maildir is required either at startup or per call, and the server will not create a missing mailbox. `read_all_new_mail` returns unacknowledged replies to patch/cover-letter Message-IDs recorded in review series manifests under the review state directory, from both `new/` and `cur/`; outbound patches and unrelated mail are hidden by default. Set `include_unmatched=true` per call to opt into standalone Maildir behavior. `acknowledge_mail` applies the same visibility filter, so hidden mail cannot be acknowledged accidentally. Reading never changes mailbox state. `acknowledge_mail` accepts one stable `message_id` or a list `message_ids` for bulk acknowledgement. Acknowledgement atomically moves a message from `new/` to `cur/` with the standard `S` flag; repeated acknowledgements succeed. Message-ID is the identity where present, otherwise `sha256:<digest>` of raw message bytes. A mailbox lock serializes this server's scans and mutations; Maildir producers must use normal atomic Maildir delivery. Malformed files are skipped and reported. The default listing limit is 100; pass `limit` and `offset` for pagination. `wait_for_mail` polls for visible unacknowledged messages and returns the same parsed message records as a listing, or `status: timeout` with an empty list. Its timeout defaults to 30 seconds, accepts 0–3600 seconds (hard maximum one hour), and polls every second by default; `poll_interval` may be set from 0.05 to 30 seconds. Calls never wait indefinitely. This is polling, not filesystem event notification. This MUA only reads/marks local mail and does not send messages or expand recipients.

## Data flow and trust boundaries

```mermaid
flowchart LR
    operator[Operator] -->|configure and review| host[MCP host]
    subgraph controller_host[Controller host — trusted runtime]
        host <-->|MCP requests and results| controller[FastMCP controller / AgentController]
        controller -->|prompts and tool calls| model[Configured model endpoint]
        checkout[Launched Git checkout] -->|copy snapshot; fetch refs| mirror[Managed bare Git reference repository]
        mirror -->|Git objects via alternates| snapshot[Private per-agent snapshot / work repository]
        controller -->|creates and supervises| worker
        subgraph sandbox[Bubblewrap worker sandbox]
            worker[Agent worker]
            tools[Enabled MCP tools]
            worker -->|invoke| tools
            worker -->|read and edit| snapshot
            mirror -.->|read-only mount; Git object source| worker
        end
        discovery["Installed MCP entry points"] -->|operator allowlist selects| tools
        controller -->|submit commit for publication| mirror
        mirror -->|submitted patch artifacts| review[Review state]
    end
    subgraph remote_host[Optional remote host — separate trust boundary]
        service[Remote-agent service]
        remotemirror[Remote bare project mirror]
        remotework[Private agent Git work repository]
        service -->|sync refs and working-tree files| remotemirror
        remotemirror -->|--reference object store| remotework
        service -->|start and supervise| remote_worker[Sandboxed remote worker]
        remote_worker -->|read and edit| remotework
        remotemirror -.->|read-only sandbox mount| remote_worker
    end
    controller <-->|remote-agent protocol| service
    remotemirror -->|published submission patches| review
    review -->|operator reviews; applies separately| operator
```

Local starts refresh a managed bare mirror under the controller state directory from the launched checkout's Git refs. Each worker receives a private snapshot whose Git object database may use that mirror as an external alternate; the mirror is mounted read-only in Bubblewrap and must remain available while snapshots depend on it. Agent-created commits are published to the mirror through the trusted controller callback. Remote starts synchronize refs and working-tree files to a remote bare project mirror; the remote service creates a private clone with `git clone --no-local --no-checkout --reference`, seeds refs into the clone and checks out the captured base commit. That clone intentionally depends on the reference repository's objects (it is not dissociated), and the mirror is mounted read-only in the worker sandbox. In both modes, submitted patches are for operator review; submission does not itself integrate changes into the source checkout.

Installed MCP entry points are dependencies available to the worker runtime, not project-provided tools: discovery lists installed entry points and the operator allowlist gates invocation. The model endpoint and MCP server code are external dependencies; only install MCP server code trusted by the operator.

## Requirements and setup

Python 3.11 or newer is required. Local execution requires Bubblewrap and the OS facilities required by the sandbox. Install the package and its declared FastMCP and OpenAI dependencies into a virtual environment:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
```

For a distributable install and deployment prerequisites, see [package installation](docs/guides/package-installation.md). Do not install untrusted MCP server packages into the trusted agent environment.

## Configuration

Create a private model configuration file (see [`model-config.example.toml`](docs/guides/model-config.example.toml)); the controller reads `[settings]` fields `base_url`, `api_key`, `model`, and API mode. Remote acknowledged list-inbox retention is set by `[settings].list_inbox_retention_days` in this same TOML (default 30 days); `TGIT_AGENT_LIST_INBOX_RETENTION_DAYS` is no longer supported. Set `TGIT_AGENT_LLM_CONFIG` to the file path. Do not commit real credentials. The environment-variable inventory is summarized in the configuration guide; runtime paths, credentials, process wiring, and deployment toggles remain environment/deployment concerns rather than being migrated wholesale.

Useful environment settings include `TGIT_AGENT_STATE_DIR` and `TGIT_AGENT_SNAPSHOT_DIR` for controller storage. Per-agent Maildirs are created outside snapshots/sandboxes at `$TGIT_AGENT_STATE_DIR/mailboxes/<agent_id>` (or the default controller state root), with read/ack available only through the authenticated agent controller socket; there is no inbox listing, cross-agent access, or send tool. Mailboxes are removed when agents are reaped.  `TGIT_AGENT_MAX_MODEL_CALLS` and `TGIT_AGENT_MAX_RUNTIME_SECONDS` for limits, and `TGIT_AGENT_REMOTE` to enable remote mode. Local managed bare Git reference repositories are created beneath `$TGIT_AGENT_STATE_DIR/project-mirrors` (or the default controller state directory), stored at `<project-name>/root`, where `<project-name>` follows the remote convention of replacing path separators in the resolved checkout path with underscores; each start fetches project refs into that mirror. Using the full resolved path keeps same-basename checkouts distinct without opaque hash names. Snapshots may depend on its object store, so do not remove the mirror while such snapshots are in use. In remote mode, the remote project root and SSH/deployment settings come from `remote_agent_config.py`. A project's bare mirrors are colocated beneath `<projects>/<project>/`: the superproject is `root`, and validated module mirrors are sibling directories. Names derive from the source project path and collisions are warned about rather than treated as authorization. Recursive submodules require `.gitmodules` sibling-relative `../<module>` URLs and are subject to depth/count/path/cycle and clean-checkout restrictions; synchronization pushes refs and the exact base commit before start. Remote mirror/work-directory cleanup and garbage collection are not automatic. See [remote project synchronization](docs/design/project-git-mirrors.md) and deployment docs before enabling remote mode. `TGIT_AGENT_DEFAULT_TOOLS` / operator allowlisting gates MCP tool invocation.

The MCP server uses the directory from which it is launched as its project root. Start it with `tgit-agent-controller` (or `python -m mcp_agent`) in the target Git checkout and configure it in the MCP host.

## Common workflow

1. Launch the controller from a Git project and configure its model endpoint and tool allowlist.
2. Use the `start_agent` tool with a request containing `schema_version: 1` and a task; optional fields include a name, history, limits, and a configured personality.
3. Call `list_remote_agents` for all agent metadata plus the cached `history_summary` field (null until summarized); call `summarize_agent_history` on demand. Cached summaries are persisted per agent and invalidated automatically whenever history is appended.
4. Review the generated commits/patch series before applying them to the main project.
5. Use `list_agents_requiring_attention` to find waiting agents and all submitted patches. `reap_agents(agent_ids)` is limited to stopped/failed agents without submissions; submitted patches and awaiting-review agents are explicitly excluded to preserve review artifacts. For an inactive submission, use `nack_agent_patch(agent_id, reason=None)` to record an operator rejection (distinct from `acknowledge_agent_patch_applied`). Rejection retains submitted metadata and artifacts; it permits later reaping of the controller snapshot/state. Live agents must first be stopped.

`halted` means the worker exited naturally; `stopped` means it was explicitly terminated (including controller shutdown). A live waiting worker can receive follow-up messages in place. After restart, inactive halted or stopped agents can be recovered: continuation creates a new agent from the persisted transcript plus supplied messages and the saved private project snapshot. The original record and snapshot are never modified; the response identifies the child and its `parent_agent_id`. An in-progress guard prevents concurrent recovery from duplicating a child. Recovery requires a valid managed snapshot and is refused if a patch was submitted, to prevent duplicate submissions. Inactive `awaiting_review` and `review_received` agents are not restarted; submitted work stays available for review. `failed` and `reaped` agents are also not recoverable (reaped records/snapshots are removed).

When `import_pending_remote_agent_patches` imports a newly submitted patch for an agent listed as `halted`, it writes an operator notice to the review Maildir (`TGIT_REVIEW_MAILDIR`, or by default `$XDG_STATE_HOME/tgit-review/incoming`, falling back to `~/.local/state/tgit-review/incoming`). This is a local Maildir notification, not SMTP or a system `sendmail` invocation; operators can read it with Maildir-capable mail clients (for example, configure Mutt to use that path). The notice contains the agent ID/name, state, review series, submitted head and base, and guidance to review before further work. It does not include patch content. Idempotent imports and scans without a patch do not notify. Only `halted` is notified; other states are deliberately excluded. Filesystem/mailbox failures are reported as an import error rather than silently changing agent state.

## Agent retention cleanup

Use the operator CLI to reduce old agent records: `tgit-agent-cleanup --older-than-days 30` prints a dry-run report by default. Add `--apply` to remove eligible records, or `--remote` to invoke cleanup on the configured remote service (remote service storage is cleaned, not local client data). For example: `tgit-agent-cleanup --older-than-days 30 --include-unresolved-questions --include-unacknowledged-submissions --remote --apply`. Only stopped/failed agents older than the cutoff are eligible; running, starting, and stopping agents are never removed. Unresolved operator questions and unacknowledged submissions are retained unless explicitly opted in with `--include-unresolved-questions` and/or `--include-unacknowledged-submissions`. These flags can permanently lose agent history, unanswered questions, or submitted-work context; use the independent flags only for categories you have reviewed. Review artifacts and shared project mirrors are retained. Cleanup uses the normal guarded reap path and does not remove shared project mirrors or review artifacts. Inspect the report before applying.

## Local Mutt review mail

The wrapper installed with `python mcp_tgit_review.py --install-mutt-sendmail PATH` opens the local review Maildir and captures outgoing review mail locally; it does not send mail through SMTP. It also runs Mutt with `copy=no` and `record=""` so outgoing review messages are not saved to the account's sent-mail folder, which may be synced to a mail provider. The launcher explicitly reads `~/.config/tgent/muttrc` (or `$XDG_CONFIG_HOME/tgent/muttrc` when `XDG_CONFIG_HOME` is set) with Mutt's `-F` option. On first use it creates a private default config enabling the `glow -p` pager; edit this file to customize review presentation. Its mailcap defaults use glow for Markdown/plain text and colordiff for diff/patch content (install those tools to use those viewers). The launcher never overwrites an existing config.

## Agent personalities

Personalities are inline prompt text configured under `[personalities]` in `.agent-sandbox.toml` at the project root. The default personality is the existing built-in worker prompt and needs no configuration. Configure deployment-wide personalities in the controller project's TOML; a started repository's TOML entries override entries with the same name. Select one with `personality = "reviewer"` in a start request. Unknown names are rejected. Prompt text is TOML string content, never a path; requests cannot provide arbitrary prompt files.

```toml
version = 1

[personalities]
reviewer = "Be especially careful to identify correctness and security risks before suggesting changes."
```

## Tests

Run the repository test suite from the checkout with pytest:

```sh
python -m pytest
```

The project also exposes MCP test-runner resources for unittest, pytest and doctest execution.

## Build and deployment

Build a wheel with `python -m build --wheel` and install it in the trusted runtime environment. For remote deployments, use `tgit-deploy-remote-agent` to sync the application and environment, then `tgit-prepare-remote-runtime` to publish the remote Bubblewrap runtime. See [package installation](docs/guides/package-installation.md) for the supported sequence and security details.
