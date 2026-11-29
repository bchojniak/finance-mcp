# Private MCP client access

Every MCP HTTP request (local, Tailscale, or OpenAI tunnel) is checked for the `X-Finance-MCP-Key` header before reaching FastMCP or Pluggy.

## Issue keys

```bash
python3 deploy/manage_access.py issue grok-bot
python3 deploy/manage_access.py issue local-client
python3 deploy/manage_access.py issue pi-agent
python3 deploy/manage_access.py issue openai-tunnel
```

Keys are written to `.access/<client>.key` (mode `0600`) and their SHA-256 digests are stored in `.access/clients.json`. `.access/` is excluded from Git and Docker builds.

## Rotate or revoke

```bash
python3 deploy/manage_access.py rotate grok-bot
python3 deploy/manage_access.py revoke local-client
```

Apply the updated single-line `.access/clients.json` as `FINANCE_MCP_CLIENTS` in Railway and redeploy.

## Optional manual sync permission

Read-only mode is enabled by default (`FINANCE_MCP_READ_ONLY=true`). To allow `trigger_sync` for a specific client:

1. Set `FINANCE_MCP_READ_ONLY=false` on the Railway service.
2. Run `python3 deploy/manage_access.py grant-write <client>` and update `FINANCE_MCP_CLIENTS`.
