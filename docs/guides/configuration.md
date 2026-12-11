# MCPHub setup and workflow

## Usecase and workflow

Delegate a requested change in the Git checkout opened by MCPHub to an isolated coding agent. The agent edits a private snapshot; inspect its submitted patch series and decide separately whether to integrate it. `mcp_agent` manages agents, model access, and submission/review lifecycle. `mcp_tgit` supplies project Git operations to worker sessions. `mcp_tgit_review` supports review/import and patch management. `mcp_mua` reads and acknowledges local Maildir review messages; it does not send mail. These are separate trusted MCP servers.

## Install

Install Python 3.11+, Bubblewrap, Git, and (for remote workers) SSH.
```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
```
Copy [model-config.example.toml](model-config.example.toml) to a private file, set endpoint/model/key, and export `TGIT_AGENT_LLM_CONFIG` to its absolute path. Never commit real secrets.

The project scripts are `tgit-agent-controller` (`mcp_agent:main`) and `tgit-mail-mua` (`mcp_mua:main`); both are declared in `pyproject.toml`. Example MCPHub configuration (change paths):
```json
{
 "mcpServers": {
  "tgit-agent": {
   "command": "/absolute/path/.venv/bin/tgit-agent-controller",
   "cwd": "/absolute/path/to/git-checkout",
   "env": {"TGIT_AGENT_LLM_CONFIG": "/absolute/path/private/model.toml"}
  }
 }
}
```
Only enable trusted installed servers; `mcp_tgit`, `mcp_tgit_review`, and `mcp_mua` are not script entry points and need MCPHub server configuration compatible with your installation.

## Remote mode

Create `~/.config/tgent/remote-agent.toml` with SSH alias and absolute remote base directory; verify key-based SSH first. Include the SSH agent socket for authentication:
```json
{
 "mcpServers": {
  "tgit-agent": {
   "command": "/absolute/path/.venv/bin/tgit-agent-controller",
   "cwd": "/absolute/path/to/git-checkout",
   "env": {"TGIT_AGENT_REMOTE": "1", "TGIT_AGENT_LLM_CONFIG": "/absolute/path/private/model.toml", "SSH_AUTH_SOCK": "${SSH_AUTH_SOCK}"}
  }
 }
}
```
Confirm MCPHub expands the expression and can access the socket. See [runtime installation](package-installation.md) for deployment.

## Use

Call `start_agent` with a task and `schema_version: 1`; inspect progress/history and submitted patches with review tools. Read review mail with MUA if configured. Apply accepted patches yourself: submission never merges into the checkout.

---

# Configuration

## Virtual mailing-list delivery configuration

Virtual-list delivery uses one shared JSON authority for local and remote membership. Schema version 1 requires `schema_version`, a positive monotonically increasing `revision`, `delivery_policy: {"mode":"explicit_subscriptions"}`, and a `lists` object mapping list IDs to arrays of stable recipient IDs. Example: `{"schema_version":1,"revision":1,"delivery_policy":{"mode":"explicit_subscriptions"},"lists":{"review":["operator","agent_a"]}}`. The loader rejects malformed or unsupported data; updates should be written with `virtual_list_config.write_config`, which validates and atomically replaces the file with restrictive permissions. Replication must use an authenticated publisher and succeed with an exact revision and SHA-256 digest acknowledgement before delivery proceeds. Retries of an identical snapshot are safe; stale or conflicting revisions are rejected. No recipients are inferred from message headers.

This repository currently provides the schema, local application API, and remote replica primitives, but not deployment trust/key provisioning or an active network transport/config-change watcher. Remote delivery must remain blocked until a deployment supplies that authenticated transport and confirms the remote replica is current. files guide

This guide identifies the configuration files present in the repository and gives safe templates for adapting them. Replace paths and hostnames for your installation. Never put a real model/API credential in a checked-in file; use a private local config file and restrict its permissions (for example, `chmod 600`). Examples use visibly fake placeholders.

## MCPHub server registry

The example `.mcphub/servers.json` configures MCPHub's `mcpServers` registry. Its checked-in absolute paths are machine-specific. A local example:

```json
{
  "mcpServers": {
    "agent": {
      "command": "/path/to/tgit-agent/.venv/bin/python",
      "args": ["/path/to/tgit-agent/mcp_agent.py"],
      "env": {"TGIT_AGENT_REMOTE": "false"},
      "disabled": false,
      "disabled_tools": [],
      "custom_instructions": {"disabled": false}
    },
    "pytest": {
      "command": "/path/to/tgit-agent/.venv/bin/python",
      "args": ["/path/to/tgit-agent/mcp_test_runner.py"],
      "env": {},
      "disabled": false,
      "disabled_tools": [],
      "custom_instructions": {"disabled": false}
    }
  },
  "nativeMCPServers": {}
}
```

Each entry launches a local program via `command` and `args`; substitute absolute paths appropriate to the host. MCPHub-specific properties such as `disabled_tools` are host controls. To enable remote agent mode, set `TGIT_AGENT_REMOTE` to `true` and configure SSH authentication as described below. Only enable tools you trust.

## Model client TOML (`config.toml`)

`llm.py` reads TOML with a required `[settings]` table. `base_url`, `api_key`, and `model` are required; `api` may be `chat.completions` (default) or `responses`; `reasoning_effort` defaults to `low`. Optional request options go in `[chat_completions]` or `[responses]`, but cannot override reserved request fields such as model, messages/input, tools, tool choice, or token limits. The file is `config.toml` unless `TGIT_AGENT_LLM_CONFIG` selects another.

```toml
[settings]
base_url = "https://api.example.invalid/v1"
api_key = "REPLACE_WITH_YOUR_SECRET"
model = "your-model-name"
api = "chat.completions"
reasoning_effort = "low"
# Retain acknowledged remote list-inbox items for this many days (default: 30).
list_inbox_retention_days = 30

[chat_completions]
# Optional provider-specific settings may go here.
```

The optional `[settings].list_inbox_retention_days` controls retention of acknowledged items in the remote list-inbox spool (default 30; negative values disable deletion). It is read from the same main TOML selected by `TGIT_AGENT_LLM_CONFIG`, defaulting to `config.toml`. The environment variable `TGIT_AGENT_LIST_INBOX_RETENTION_DAYS` is not supported; configure this value in TOML.

The repository's `config.ini` is a legacy INI-format example, not the format loaded by `LLMClient`. Use TOML for the running agent; do not assume INI is interchangeable. Keep credentials out of source control and deployment logs.

## Prompt personalities (`.agent-sandbox.toml`)

The optional `.agent-sandbox.toml` at a Git project root is versioned TOML. `[personalities]` contains named inline prompt text, not paths. A started project may override same-named entries from the controller project's config. By default, the target project's root `AGENT.md` is included as per-agent system-prompt context after the personality prompt and before available tools. Only that exact root file is considered (no recursive search and no controller/repository guidance file); symlinks are rejected, input must be UTF-8 and at most 32 KiB, and unreadable/invalid files fail agent startup. Set `[personality_settings.NAME].include_agent_md = false` to opt out for a personality. `[home]` optionally requests home-relative mounts; these are requests, not authorization, and the trusted controller must independently allow them.

```toml
version = 1

[personalities]
reviewer = "Review changes for correctness, security, and regression risks. Be specific and prioritize actionable findings."
implementer = "Make the smallest maintainable change that satisfies the task. Run relevant tests and report remaining risks."

[personality_settings.reviewer]
include_agent_md = false
subscriptions = ["review"]

[home]
read_only = []
read_write = []
```

Omit `[home]` if mounts are not needed. Keep prompt text inline; do not configure a prompt file/path. Select a configured personality by name in the start request. A controller project's TOML may also provide deployment-wide personality definitions. `personality_settings.NAME.subscriptions` is an optional list of virtual-list IDs for agents started with that personality; this is configuration-controlled, never worker self-service. The local Phase 5 ledger versions changes and tombstones removals. Remote replication is not implemented; remote fanout must remain disabled until an authenticated authority/watermark API exists.

## Remote deployment TOML

The local deployment config is `~/.config/tgent/remote-agent.toml` by default; deployment commands accept an explicit config path. It must contain exactly two string keys, with no sections, extras, or secrets:

```toml
ssh_host = "agent-user@example-host"
remote_base_dir = "/srv/tgent"
```

`ssh_host` is an SSH alias or `user@host`; provision SSH keys and host trust through SSH configuration. `remote_base_dir` must be an absolute non-root POSIX path without `.` or `..` components. Managed `projects`, `runtime`, `uploads`, `state`, `snapshots`, and `logs` directories are derived beneath it. Deployment uses SSH and rsync. This file contains no API key.

## Remote-side service model API/key

The service location comes from the local deployment TOML above (or `--base-dir` when directly starting the service). For model calls, the remote service reads the TOML named by `TGIT_AGENT_LLM_CONFIG`; the installed unit defaults it to `%h/.config/tgent/config.toml`. Create that file on the remote host with the model provider URL/model appropriate to that host, for example:

```toml
[settings]
base_url = "https://api.example.invalid/v1"
api_key = "REPLACE_WITH_REMOTE_HOST_SECRET"
model = "your-remote-model"
api = "responses"
reasoning_effort = "low"
```

Use a real secret only in a private remote-side file or suitable secret-management mechanism; never put it in `remote-agent.toml`, MCPHub JSON, the repository, or docs. Restrict access (for example, mode `600`) and ensure the service account can read it. For a self-hosted endpoint use its reachable URL and the credential it requires. Do not add API/key fields to `remote-agent.toml`; its strict schema rejects extras. Model credentials belong to the model-client config on the host making model calls.

## Environment-variable inventory

The codebase uses environment variables for several distinct purposes. This inventory is a classification, not a migration plan:

- **Good candidates for TOML options:** behavior/policy defaults such as `TGIT_AGENT_MAX_MODEL_CALLS`, `TGIT_AGENT_MAX_RUNTIME_SECONDS`, and `TGIT_AGENT_MAIL_PUMP_INTERVAL`; review presentation defaults such as `TGIT_REVIEW_REPLY_TO`. Their TOML placement should be considered with the owning subsystem before migration. Retention is already TOML-only: `[settings].list_inbox_retention_days`; `TGIT_AGENT_LIST_INBOX_RETENTION_DAYS` is unsupported.
- **Paths / deployment selection:** `TGIT_AGENT_LLM_CONFIG`, `TGIT_AGENT_STATE_DIR`, `TGIT_AGENT_SNAPSHOT_DIR`, `TGIT_REVIEW_STATE_DIR`, `TGIT_REVIEW_MAILDIR`, `TGIT_REVIEW_LIST_INBOX`, `XDG_STATE_HOME`, and `TGIT_AGENT_REMOTE`. These select files, storage roots, or deployment mode and are naturally supplied by the launcher/service environment; some could have TOML equivalents but require precedence and lifecycle design.
- **Runtime plumbing / secrets / process context:** `PATH`, `HOME`, `USER`, `AGENT_CONTROLLER_SOCKET`, `AGENT_ID`, `AGENT_BASE_COMMIT`, `AGENT_SYSTEM_PROMPT`, `AGENT_PROJECT_GUIDANCE`, `TGIT_INTERACTIVE_SOCKET`, `TGIT_REVIEW_EDITOR`, and `TGIT_INTERACTIVE_TIMEOUT_S`. These are inherited process context, authenticated IPC wiring, or local executable/runtime overrides; TOML would be inappropriate for several and unsafe for credentials or caller-specific values.
- **Specialized runtime controls:** `TGIT_AGENT_DEFAULT_TOOLS` selects an allowlist, while test-only `PATH` changes are harness behavior. Keep security-sensitive tool authorization in trusted controller configuration; do not make worker-provided environment values authoritative.

Several environment variables are read only by compatibility/deployment adapters; before moving any of them, check all consumers and precedence. This inventory deliberately does not migrate unrelated settings.

## Mutt review configuration (`.muttrc`)

The repository does not include a muttrc. Install the project's wrapper (from the checkout containing `mcp_tgit_review.py`):

```sh
python mcp_tgit_review.py --install-mutt-sendmail "$HOME/.local/bin/tgit-review-mutt"
```

The executable is both a launcher and Mutt's sendmail hook. Invoked without arguments, it opens the review Maildir (by default `$XDG_STATE_HOME/tgit-review/incoming`, or `~/.local/state/tgit-review/incoming`; `TGIT_REVIEW_MAILDIR` overrides it). The launcher starts Mutt with `-F /dev/null`, isolating it from normal Mutt settings such as a provider-synced sent-mail folder. Lifecycle notifications are labeled `text/markdown`; configure a Markdown-capable pager/mailcap handler if desired. Invoked with Mutt's sendmail flags, it captures the composed message into that local Maildir. It does not deliver externally. Use this dedicated profile/launcher for review only, never as your normal email transport.

Example `~/.muttrc-review` (replace the wrapper path; the mailbox path here tracks the same default/override):

```muttrc
# Local tgit review only. Do not include your ordinary email muttrc.
set sendmail = "/home/you/.local/bin/tgit-review-mutt"
set smtp_url = ""
set copy = no
set record = ""
set folder = "~/Maildir"
set spoolfile = "~/.local/state/tgit-review/incoming"
set mbox = "~/Maildir"
set realname = "Your Name"
set from = "you@localhost"
set use_from = yes
set editor = "vim"
set edit_headers = yes
set sort = threads
set sort_aux = reverse-date
set sort_re = yes
set sort_browser = reverse-date
set index_format = "%4C %Z %{%b %d} %-18.18F %s"
set pager_index_lines = 5
set mark_old = no
set header_cache = "~/.cache/mutt-review/headers"
set mail_check = 60
set timeout = 30
ignore *
 unignore From: To: Cc: Date: Subject: Reply-To: Message-ID: In-Reply-To: References:

# Reply only to sender (not Reply-To-All). Standard r opens a reply draft.
macro index,pager r "<reply>" "Reply to sender in draft"
```

Use the actual path for `spoolfile` if `TGIT_REVIEW_MAILDIR` points elsewhere. The wrapper itself selects the configured review Maildir when launched without a mailbox argument, so the simplest route is to run `~/.local/bin/tgit-review-mutt`; Mutt invoked with an explicit mailbox path uses that path. `header_cache`'s parent directory should exist and be private. Remove `set from`/`realname` if you prefer Mutt's defaults. Confirm your Mutt build supports the options you retain (`mutt -v`; some NeoMutt-only options vary). `sort=threads` groups related messages; standard Mutt keys such as `T` for thread actions and `v` for MIME parts remain available.

### One-key acknowledgement: open a draft, inspect, then send

A one-key macro that silently sends a reply is risky: it can capture an unintended reply without showing the recipient/body, and Mutt's reply/template handling differs by version. This profile instead makes one key open a normal sender-only reply draft with a canned acknowledgement inserted into the body, then leaves the user in the editor to inspect/edit it. Sending is **not** automatic: use Mutt's usual send confirmation after inspection; the wrapper then captures that message locally only.

Save this helper as `~/.local/bin/tgit-review-ack-editor`, make it executable (`chmod 700 ~/.local/bin/tgit-review-ack-editor`), and set `TGIT_REVIEW_EDITOR` to your preferred editor (for example `vim`). The helper appends the text once when Mutt invokes it for a draft, then replaces itself with the configured editor. It quotes the editor path as one executable name; to use editor flags, configure a small personal launcher script instead.

```python
#!/usr/bin/env python3
import os
import sys

if len(sys.argv) < 2:
    raise SystemExit("expected Mutt's draft filename")
path = sys.argv[-1]
with open(path, "rb+") as draft:
    content = draft.read()
    if b"Thanks for the review. Acknowledged." not in content:
        draft.seek(0, os.SEEK_END)
        draft.write(b"\n\nThanks for the review. Acknowledged.\n")
os.execvp(os.environ.get("TGIT_REVIEW_EDITOR", "vi"),
          [os.environ.get("TGIT_REVIEW_EDITOR", "vi"), path])
```

Add these lines to the dedicated profile (the editor executable is the helper, not `vim`):

```muttrc
set editor = "~/.local/bin/tgit-review-ack-editor"
macro index,pager A "<reply>" "Reply with acknowledgement draft"
```

Use `A` on the review message in the index or pager. `<reply>` creates a sender-only reply and invokes the configured editor, which adds the canned sentence and opens the draft. Inspect To/Cc and quoted body before sending. Afterward, restore the ordinary editor by changing `set editor` back to `vim` (or remove the helper setting); do not rely on a macro to switch options inside error-prone editor/send sequences. The key `A` is intentionally not bound to automatic send. Mutt's reply macro key notation is longstanding, but verify with your installed version using a test message before relying on it; if unsupported, use `r` and edit the draft manually. The helper's behavior is intentionally draft-only and does not perform shell interpolation or invoke a shell command from Mutt's macro string.

For a final safety check, send a test reply to a test review message and confirm the resulting message appears in the configured review Maildir. That verifies local capture, **not** external email delivery. A remote mail pump/synchronizer, if separately installed and configured, is responsible for any onward transfer; this project's wrapper does not run one. Replies are associated with a review through `In-Reply-To`/`References`; the review server can use them in review correspondence, but this does not turn the capture hook into general-purpose SMTP or an agent-mail router.

## References

- [Agent personalities overview](../../README.md#agent-personalities)
- [Package installation and remote deployment](package-installation.md)
- [Remote project synchronization](../design/project-git-mirrors.md)
