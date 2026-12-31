# SSH MCP Bridge Plugin (`plugins/ssh-bridge`)

Optional zero-dependency stdio bridge for multi-machine agent setups where the authoritative `agentbus` SQLite database lives on a remote Linux host and local coding agents (Mac/Linux) connect over SSH.

## Features
- Pure Python 3 standard library.
- Isolates SSH stderr into a log file so MCP JSON-RPC stdout framing is never corrupted.
- Auto-reconnects and replays the MCP `initialize` handshake after laptop sleep or transient network drops.
- Retries safe reads (`board_read`, `board_history`) and idempotent writes (`idempotency_key` or explicit `id`/`step_id`).

## Configuration (Environment Variables)
- `AGENTBUS_SSH_HOST`: SSH host alias from `~/.ssh/config` (required; e.g., `my-agent-server`)
- `AGENTBUS_REMOTE_CMD`: remote MCP command (default: `agentbus serve-mcp`)
- `AGENTBUS_READ_TIMEOUT`: per-request timeout in seconds (default: `25`)
- `AGENTBUS_BRIDGE_LOG`: stderr log path (default: `/tmp/agentbus-bridge.log`)

## Example MCP Config
```json
{
  "mcpServers": {
    "agentbus": {
      "command": "python3",
      "args": ["/path/to/agentbus/plugins/ssh-bridge/bridge.py"],
      "env": {
        "AGENTBUS_SSH_HOST": "my-agent-server",
        "AGENTBUS_REMOTE_CMD": "/home/user/.venv/bin/agentbus serve-mcp"
      }
    }
  }
}
```
