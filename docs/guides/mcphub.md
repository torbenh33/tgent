# Hands-on MCPHub setup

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
