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

# Configuration files guide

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

[chat_completions]
# Optional provider-specific settings may go here.
```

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

[home]
read_only = []
read_write = []
```

Omit `[home]` if mounts are not needed. Keep prompt text inline; do not configure a prompt file/path. Select a configured personality by name in the start request. A controller project's TOML may also provide deployment-wide personality definitions.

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

## Mutt review configuration (`.muttrc`)

The repository does not include a muttrc. The wrapper installed by `python mcp_tgit_review.py --install-mutt-sendmail /path/to/wrapper` captures outgoing messages into the local review Maildir and does not send via SMTP. A dedicated local-review Mutt profile can use the installed wrapper as sendmail and disable sent copies:

```muttrc
# Replace paths; use this profile for local review, not normal email.
set sendmail = "/path/to/tgit-review-sendmail-wrapper"
set copy = no
set record = ""
set mbox = "~/Maildir"
set folder = "~/Maildir"
set spoolfile = "+"
```

Use this only with the local-capture wrapper; it intentionally does not deliver externally. Use the installer rather than hand-rolling a sendmail command. Do not point this profile at an external SMTP/sendmail transport. Incoming review mail uses `TGIT_REVIEW_MAILDIR` (default under the user's state directory).

## References

- [Agent personalities overview](../../README.md#agent-personalities)
- [Package installation and remote deployment](package-installation.md)
- [Remote project synchronization](../design/project-git-mirrors.md)
