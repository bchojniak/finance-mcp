import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "finance-mcp-server"))
sys.path.insert(0, str(ROOT / "deploy"))

import access_control
import manage_access


class AccessControlTests(unittest.TestCase):
    def _make_policy(self, key: str, tools=None, enabled=True):
        entry = {
            "key_sha256": hashlib.sha256(key.encode("ascii")).hexdigest(),
            "enabled": enabled,
        }
        if tools is not None:
            entry["tools"] = tools
        return json.dumps({"grok-bot": entry})

    def test_valid_key_authenticates_with_read_defaults(self):
        key = "a" * 43
        policy = access_control.AccessPolicy.from_json(self._make_policy(key))
        client = policy.authenticate(key)
        self.assertIsNotNone(client)
        self.assertEqual(client.name, "grok-bot")
        self.assertEqual(client.tools, access_control.READ_TOOLS)

    def test_invalid_or_revoked_key_rejected(self):
        key = "b" * 43
        policy = access_control.AccessPolicy.from_json(self._make_policy(key))
        self.assertIsNone(policy.authenticate("c" * 43))
        self.assertIsNone(policy.authenticate("short"))
        self.assertIsNone(policy.authenticate(None))

    def test_manage_access_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / ".access"
            manage_access.manage(directory, "issue", "grok-bot")
            manage_access.manage(directory, "issue", "local-client")
            raw = (directory / "clients.json").read_text()
            policy = access_control.AccessPolicy.from_json(raw)
            grok_key = (directory / "grok-bot.key").read_text().strip()
            self.assertEqual(policy.authenticate(grok_key).name, "grok-bot")
            self.assertNotIn("trigger_sync", policy.authenticate(grok_key).tools)

            manage_access.manage(directory, "grant-write", "grok-bot")
            policy = access_control.AccessPolicy.from_json(
                (directory / "clients.json").read_text()
            )
            self.assertIn("trigger_sync", policy.authenticate(grok_key).tools)

            manage_access.manage(directory, "revoke-write", "grok-bot")
            policy = access_control.AccessPolicy.from_json(
                (directory / "clients.json").read_text()
            )
            self.assertNotIn("trigger_sync", policy.authenticate(grok_key).tools)

            manage_access.manage(directory, "revoke", "local-client")
            self.assertFalse((directory / "local-client.key").exists())

    def test_tunnel_detection_and_validation(self):
        key = "t" * 43
        policy_json = self._make_policy(key)
        with patch.dict(
            os.environ,
            {
                "FINANCE_MCP_CLIENTS": policy_json,
                "FINANCE_MCP_TUNNEL_ENABLED": "false",
            },
            clear=True,
        ):
            self.assertFalse(access_control.check_tunnel_configuration())

        with patch.dict(
            os.environ,
            {
                "FINANCE_MCP_CLIENTS": policy_json,
                "FINANCE_MCP_TUNNEL_ENABLED": "true",
                "FINANCE_MCP_TUNNEL_KEY": key,
            },
            clear=True,
        ):
            self.assertTrue(access_control.check_tunnel_configuration())

        with patch.dict(
            os.environ,
            {
                "FINANCE_MCP_CLIENTS": policy_json,
                "FINANCE_MCP_TUNNEL_ENABLED": "true",
                "FINANCE_MCP_TUNNEL_KEY": "wrong" * 10,
            },
            clear=True,
        ):
            with self.assertRaises(RuntimeError):
                access_control.check_tunnel_configuration()


if __name__ == "__main__":
    unittest.main()
