import json
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "finance-mcp-server"))

from pluggy_client import PluggyClient, PluggyError, parse_items_config

XP_ITEM_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
NU_ITEM_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
XP_BANK_ACCT = "11111111-1111-1111-1111-111111111111"
XP_CARD_ACCT = "22222222-2222-2222-2222-222222222222"
NU_BANK_ACCT = "33333333-3333-3333-3333-333333333333"
OTHER_ACCT = "99999999-9999-9999-9999-999999999999"
XP_INV_ID = "44444444-4444-4444-4444-444444444444"
BILL_ID = "55555555-5555-5555-5555-555555555555"


def make_mock_client():
    auth_calls = {"count": 0}
    soon_due = (date.today() + timedelta(days=30)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)

        if path == "/auth" and request.method == "POST":
            auth_calls["count"] += 1
            return httpx.Response(200, json={"apiKey": f"key-{auth_calls['count']}"})

        if request.headers.get("X-API-KEY") not in {"key-1", "key-2"}:
            return httpx.Response(401, json={"message": "Unauthorized"})

        if path == f"/items/{XP_ITEM_ID}" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": XP_ITEM_ID,
                    "status": "UPDATED",
                    "executionStatus": "SUCCESS",
                    "lastUpdatedAt": "2026-11-29T18:34:00Z",
                    "consentExpiresAt": "2027-11-29T18:34:00Z",
                    "products": ["ACCOUNTS", "CREDIT_CARDS", "INVESTMENTS"],
                    "connector": {"id": 200, "name": "MeuPluggy", "isOpenFinance": True},
                },
            )
        if path == f"/items/{NU_ITEM_ID}" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": NU_ITEM_ID,
                    "status": "UPDATED",
                    "executionStatus": "SUCCESS",
                    "lastUpdatedAt": "2026-11-29T18:30:00Z",
                    "consentExpiresAt": "2027-11-29T18:30:00Z",
                    "products": ["ACCOUNTS"],
                    "connector": {"id": 200, "name": "MeuPluggy", "isOpenFinance": True},
                },
            )
        if path == f"/items/{XP_ITEM_ID}" and request.method == "PATCH":
            return httpx.Response(
                200,
                json={
                    "id": XP_ITEM_ID,
                    "status": "UPDATING",
                    "executionStatus": "CREATED",
                    "connector": {"id": 200, "name": "MeuPluggy"},
                },
            )
        if path == "/accounts":
            item_id = params.get("itemId")
            if item_id == XP_ITEM_ID:
                results = [
                    {
                        "id": XP_BANK_ACCT,
                        "itemId": XP_ITEM_ID,
                        "type": "BANK",
                        "subtype": "CHECKING_ACCOUNT",
                        "name": "XP Conta",
                        "balance": 15000.0,
                        "currencyCode": "BRL",
                    },
                    {
                        "id": XP_CARD_ACCT,
                        "itemId": XP_ITEM_ID,
                        "type": "CREDIT",
                        "subtype": "CREDIT_CARD",
                        "name": "XP Visa Infinite",
                        "balance": 4200.5,
                        "currencyCode": "BRL",
                        "creditData": {"brand": "VISA", "creditLimit": 50000.0},
                    },
                ]
            else:
                results = [
                    {
                        "id": NU_BANK_ACCT,
                        "itemId": NU_ITEM_ID,
                        "type": "BANK",
                        "subtype": "CHECKING_ACCOUNT",
                        "name": "Nu Pagamentos PJ",
                        "balance": 8000.0,
                        "currencyCode": "BRL",
                    }
                ]
            if params.get("type"):
                results = [r for r in results if r["type"] == params["type"]]
            return httpx.Response(200, json={"results": results})

        if path == "/v2/transactions":
            if params.get("after") == "opaque-cursor-1":
                return httpx.Response(200, json={"results": [], "next": None})
            if params.get("accountId") == XP_CARD_ACCT:
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "id": "tx-bill-1",
                                "accountId": XP_CARD_ACCT,
                                "date": "2026-11-20T12:00:00Z",
                                "description": "UBER *TRIP",
                                "amount": 55.0,
                                "currencyCode": "BRL",
                                "type": "DEBIT",
                                "creditCardMetadata": {"billId": BILL_ID},
                            }
                        ],
                        "next": None,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "tx-1",
                            "accountId": XP_BANK_ACCT,
                            "date": "2026-11-28T10:00:00Z",
                            "description": "PIX Padaria Pão Quente",
                            "amount": -42.5,
                            "currencyCode": "BRL",
                            "type": "DEBIT",
                            "category": "Alimentação",
                            "merchant": {"name": "Padaria Pão Quente"},
                        },
                        {
                            "id": "tx-2",
                            "accountId": XP_BANK_ACCT,
                            "date": "2026-11-27T10:00:00Z",
                            "description": "Transferência recebida",
                            "amount": 1000.0,
                            "currencyCode": "BRL",
                            "type": "CREDIT",
                        },
                    ],
                    "next": f"?accountId={XP_BANK_ACCT}&after=opaque-cursor-1",
                },
            )

        if path == "/transactions":
            return httpx.Response(410, json={"message": "Deprecated"})

        if path == "/bills":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": BILL_ID,
                            "dueDate": "2026-12-10T00:00:00Z",
                            "totalAmount": 4200.5,
                            "totalAmountCurrencyCode": "BRL",
                            "minimumPaymentAmount": 630.0,
                        }
                    ],
                    "totalPages": 1,
                },
            )

        if path == "/investments":
            if params.get("itemId") == XP_ITEM_ID:
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "id": XP_INV_ID,
                                "itemId": XP_ITEM_ID,
                                "name": "CDB Banco X 115% CDI",
                                "type": "FIXED_INCOME",
                                "subtype": "CDB",
                                "balance": 100000.0,
                                "currencyCode": "BRL",
                                "dueDate": f"{soon_due}T00:00:00Z",
                                "issuer": "Banco X",
                            }
                        ],
                        "totalPages": 1,
                    },
                )
            return httpx.Response(200, json={"results": [], "totalPages": 1})

        if path == f"/investments/{XP_INV_ID}/transactions":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "inv-tx-1",
                            "type": "BUY",
                            "amount": 95000.0,
                            "date": "2026-01-15T00:00:00Z",
                        }
                    ],
                    "totalPages": 1,
                },
            )

        if path == "/loans":
            return httpx.Response(200, json={"results": [], "totalPages": 1})

        return httpx.Response(404, json={"message": f"Unhandled {path}"})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = PluggyClient(
        client_id="cid",
        client_secret="csec",
        items={"xp": XP_ITEM_ID, "nubank-pj": NU_ITEM_ID},
        base_url="https://api.pluggy.ai",
        http_client=http_client,
    )
    return client, auth_calls


class PluggyClientTests(unittest.TestCase):
    def test_parse_items_config_validation(self):
        parsed = parse_items_config(json.dumps({"xp": XP_ITEM_ID.upper()}))
        self.assertEqual(parsed, {"xp": XP_ITEM_ID})
        with self.assertRaises(RuntimeError):
            parse_items_config("{}")
        with self.assertRaises(RuntimeError):
            parse_items_config('{"Bad Alias": "' + XP_ITEM_ID + '"}')
        with self.assertRaises(RuntimeError):
            parse_items_config('{"xp": "not-a-uuid"}')
        with self.assertRaises(RuntimeError):
            parse_items_config(json.dumps({"a": XP_ITEM_ID, "b": XP_ITEM_ID}))

    def test_token_caching_and_connections(self):
        client, auth_calls = make_mock_client()
        conns = client.list_connections()
        self.assertEqual(conns["total"], 2)
        self.assertEqual(auth_calls["count"], 1)
        accts = client.list_accounts()
        self.assertEqual(accts["total"], 3)
        self.assertEqual(auth_calls["count"], 1)

    def test_account_ownership_enforcement(self):
        client, _ = make_mock_client()
        with self.assertRaises(ValueError):
            client.list_transactions(OTHER_ACCT)

    def test_transactions_cursor_query_and_bill_filter(self):
        client, _ = make_mock_client()
        res = client.list_transactions(XP_BANK_ACCT, query="pao quente", tx_type="DEBIT")
        self.assertEqual(res["returned"], 1)
        self.assertEqual(res["transactions"][0]["transaction_id"], "tx-1")
        self.assertIsNone(res["next_cursor"])

        unfiltered = client.list_transactions(XP_BANK_ACCT)
        self.assertEqual(unfiltered["returned"], 2)
        self.assertEqual(unfiltered["next_cursor"], "opaque-cursor-1")

        bill_res = client.list_transactions(XP_CARD_ACCT, bill_id=BILL_ID)
        self.assertEqual(bill_res["returned"], 1)
        self.assertEqual(bill_res["transactions"][0]["transaction_id"], "tx-bill-1")

    def test_bills_investments_summary_and_sync(self):
        client, _ = make_mock_client()
        bills = client.list_credit_card_bills(XP_CARD_ACCT)
        self.assertEqual(bills["returned"], 1)

        invs = client.list_investments(connection="xp")
        self.assertEqual(invs["returned"], 1)

        inv_txs = client.list_investment_transactions(XP_INV_ID)
        self.assertEqual(inv_txs["returned"], 1)

        summary = client.get_portfolio_summary()
        self.assertEqual(summary["totals"]["bank_cash_by_currency"]["BRL"], 23000.0)
        self.assertEqual(summary["totals"]["credit_card_balance_by_currency"]["BRL"], 4200.5)
        self.assertEqual(summary["totals"]["investments_by_currency"]["BRL"], 100000.0)
        self.assertEqual(len(summary["upcoming_maturities_90d"]), 1)

        sync = client.trigger_sync("xp")
        self.assertTrue(sync["triggered"])
        self.assertEqual(sync["connection"]["status"], "UPDATING")

    def test_api_error_never_leaks_secret(self):
        def failing_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={"message": "Forbidden"})

        client = PluggyClient(
            client_id="cid",
            client_secret="super-secret-value",
            items={"xp": XP_ITEM_ID},
            http_client=httpx.Client(transport=httpx.MockTransport(failing_handler)),
        )
        with self.assertRaises(PluggyError) as ctx:
            client.list_connections()
        self.assertNotIn("super-secret-value", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
