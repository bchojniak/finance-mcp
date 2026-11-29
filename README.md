# Finance MCP

Authenticated Streamable HTTP MCP server for querying personal Open Finance bank, card, and investment accounts via Pluggy (`api.pluggy.ai`), following the same private Railway worker architecture as `whatsapp-mcp` and `uol-mail-mcp`.

## Features

- Read-only by default (`FINANCE_MCP_READ_ONLY=true`). Open Finance data connections cannot move money, initiate Pix, or place trades.
- Strict connection scoping: only accounts and investments belonging to the item IDs configured in `PLUGGY_ITEMS` can be queried, and Pluggy's `/identity` endpoint (CPF/CNPJ/address PII) is not exposed.
- Per-client API key authentication (`X-Finance-MCP-Key`) stored as SHA-256 digests in `FINANCE_MCP_CLIENTS`.
- Prompt-injection boundary: every tool response is wrapped with `security_notice` and bounded text/result sizes.
- Private transport only: loopback Streamable HTTP exposed via Tailscale Serve (tailnet-only HTTPS, never Funnel) and/or an optional OpenAI Secure MCP Tunnel, with no public Railway domain required.

## Tools

Read tools (enabled by default):

- `list_connections` - list configured bank connections with live sync status, `last_updated_at`, and `consent_expires_at`
- `list_accounts` - list checking and credit card accounts with current balances and credit limits
- `list_transactions` - list or search account/card transactions with date range, type, bill filter, and cursor pagination
- `list_credit_card_bills` - list monthly credit card statements, due dates, and totals
- `list_investments` - list fixed income, funds, equities, Treasury bonds, rates, maturities, and issuers
- `list_investment_transactions` - list applications, redemptions, buys, and sells for an investment
- `list_loans` - list credit operations and loan contracts
- `get_portfolio_summary` - consolidated view across connections: cash, cards, investments by type, upcoming 90-day maturities, and sync health

Optional action tool (disabled by default; requires `FINANCE_MCP_READ_ONLY=false` and an explicit per-client grant):

- `trigger_sync` - request a manual Pluggy refresh (`PATCH /items/{id}`) for a connection

## Documentation

- [RAILWAY.md](RAILWAY.md) - private Railway worker deployment, Tailscale, and optional OpenAI Tunnel
- [CLIENT_AUTH.md](CLIENT_AUTH.md) - issuing, rotating, and revoking client keys
