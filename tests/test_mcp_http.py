import asyncio
import hashlib
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "finance-mcp-server"))

KEY = "k" * 43
RESTRICTED_KEY = "r" * 43
SYNC_KEY = "s" * 43
POLICY = json.dumps(
    {
        "grok-bot": {
            "key_sha256": hashlib.sha256(KEY.encode("ascii")).hexdigest(),
            "enabled": True,
        },
        "summary-only": {
            "key_sha256": hashlib.sha256(RESTRICTED_KEY.encode("ascii")).hexdigest(),
            "enabled": True,
            "tools": ["get_portfolio_summary"],
        },
        "sync-client": {
            "key_sha256": hashlib.sha256(SYNC_KEY.encode("ascii")).hexdigest(),
            "enabled": True,
            "tools": ["list_connections", "trigger_sync"],
        },
    }
)


class McpHttpTests(unittest.TestCase):
    def test_healthz_auth_and_tool_enforcement(self):
        async def run():
            with patch.dict(
                os.environ,
                {
                    "FINANCE_MCP_CLIENTS": POLICY,
                    "FINANCE_MCP_READ_ONLY": "true",
                },
                clear=False,
            ):
                import main as server_main

                app = server_main.create_http_app()
                async with server_main.mcp.session_manager.run():
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://127.0.0.1:8000"
                    ) as client:
                        # 1. Health check works without key
                        resp = await client.get("/healthz")
                        self.assertEqual(resp.status_code, 200)
                        self.assertEqual(resp.json(), {"ok": True})

                        # 2. Anonymous MCP request rejected
                        resp = await client.post(
                            "/mcp",
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                        )
                        self.assertEqual(resp.status_code, 401)

                        # 3. Authenticated tools/list exposes the 8 read tools
                        headers = {
                            "X-Finance-MCP-Key": KEY,
                            "Accept": "application/json, text/event-stream",
                        }
                        resp = await client.post(
                            "/mcp",
                            headers=headers,
                            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                        )
                        self.assertEqual(resp.status_code, 200)
                        names = {t["name"] for t in resp.json()["result"]["tools"]}
                        self.assertEqual(len(names), 8)
                        self.assertNotIn("trigger_sync", names)

                        # 4. Restricted client only sees permitted tool and gets 403 on others
                        restricted_headers = {
                            "X-Finance-MCP-Key": RESTRICTED_KEY,
                            "Accept": "application/json, text/event-stream",
                        }
                        resp = await client.post(
                            "/mcp",
                            headers=restricted_headers,
                            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                        )
                        self.assertEqual(resp.status_code, 200)
                        restricted_names = {t["name"] for t in resp.json()["result"]["tools"]}
                        self.assertEqual(restricted_names, {"get_portfolio_summary"})

                        resp = await client.post(
                            "/mcp",
                            headers=restricted_headers,
                            json={
                                "jsonrpc": "2.0",
                                "id": 4,
                                "method": "tools/call",
                                "params": {"name": "list_accounts", "arguments": {}},
                            },
                        )
                        self.assertEqual(resp.status_code, 403)

                        # 5. Tool call wraps response with security_notice
                        with patch.object(
                            server_main.pluggy,
                            "list_connections",
                            return_value={"connections": [], "total": 0},
                        ):
                            resp = await client.post(
                                "/mcp",
                                headers=headers,
                                json={
                                    "jsonrpc": "2.0",
                                    "id": 5,
                                    "method": "tools/call",
                                    "params": {"name": "list_connections", "arguments": {}},
                                },
                            )
                            self.assertEqual(resp.status_code, 200)
                            structured = resp.json()["result"]["structuredContent"]
                            payload = structured.get("result", structured)
                            self.assertIn("security_notice", payload)
                            self.assertEqual(payload["data"]["total"], 0)

        asyncio.run(run())

    def test_trigger_sync_requires_write_flag_and_client_grant(self):
        async def run():
            import importlib

            with patch.dict(
                os.environ,
                {
                    "FINANCE_MCP_CLIENTS": POLICY,
                    "FINANCE_MCP_READ_ONLY": "false",
                },
                clear=False,
            ):
                import main as server_main

                importlib.reload(server_main)
                app = server_main.create_http_app()
                async with server_main.mcp.session_manager.run():
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://127.0.0.1:8000"
                    ) as client:
                        # Read-only client still does not see trigger_sync and gets 403
                        ro_headers = {
                            "X-Finance-MCP-Key": KEY,
                            "Accept": "application/json, text/event-stream",
                        }
                        resp = await client.post(
                            "/mcp",
                            headers=ro_headers,
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                        )
                        self.assertEqual(resp.status_code, 200)
                        ro_names = {t["name"] for t in resp.json()["result"]["tools"]}
                        self.assertNotIn("trigger_sync", ro_names)

                        resp = await client.post(
                            "/mcp",
                            headers=ro_headers,
                            json={
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {"name": "trigger_sync", "arguments": {"connection": "xp"}},
                            },
                        )
                        self.assertEqual(resp.status_code, 403)

                        # Sync-granted client sees trigger_sync and can invoke it
                        sync_headers = {
                            "X-Finance-MCP-Key": SYNC_KEY,
                            "Accept": "application/json, text/event-stream",
                        }
                        resp = await client.post(
                            "/mcp",
                            headers=sync_headers,
                            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                        )
                        self.assertEqual(resp.status_code, 200)
                        sync_names = {t["name"] for t in resp.json()["result"]["tools"]}
                        self.assertEqual(sync_names, {"list_connections", "trigger_sync"})

                        with patch.object(
                            server_main.pluggy,
                            "trigger_sync",
                            return_value={"triggered": True, "connection": {"connection": "xp"}},
                        ):
                            resp = await client.post(
                                "/mcp",
                                headers=sync_headers,
                                json={
                                    "jsonrpc": "2.0",
                                    "id": 4,
                                    "method": "tools/call",
                                    "params": {"name": "trigger_sync", "arguments": {"connection": "xp"}},
                                },
                            )
                            self.assertEqual(resp.status_code, 200)
                            structured = resp.json()["result"]["structuredContent"]
                            payload = structured.get("result", structured)
                            self.assertTrue(payload["data"]["triggered"])

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
