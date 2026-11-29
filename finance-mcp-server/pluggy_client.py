"""Pluggy Open Finance REST client for configured personal connections."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import httpx

DEFAULT_API_BASE_URL = "https://api.pluggy.ai"
API_KEY_TTL_SECONDS = 105 * 60  # Pluggy apiKeys live 120m; refresh at 105m.
OWNERSHIP_CACHE_TTL_SECONDS = 300

_ALIAS_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


def _validate_iso_date(name: str, value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    if not _ISO_DATE_RE.fullmatch(cleaned):
        raise ValueError(f"{name} must be an ISO-8601 date (YYYY-MM-DD)")
    try:
        date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"{name} is not a valid calendar date") from exc
    return cleaned


def _validate_uuid(name: str, value: str) -> str:
    if not isinstance(value, str) or not _UUID_RE.fullmatch(value.strip()):
        raise ValueError(f"{name} must be a valid UUID")
    return value.strip()


def _parse_iso_date_prefix(value: Any) -> Optional[date]:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def parse_items_config(raw: str) -> dict[str, str]:
    """Parse PLUGGY_ITEMS JSON mapping alias -> Pluggy item UUID."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise RuntimeError(
            'PLUGGY_ITEMS must be a JSON object mapping aliases to item UUIDs, e.g. {"xp":"<uuid>"}'
        ) from None
    if not isinstance(data, dict) or not data:
        raise RuntimeError("PLUGGY_ITEMS must be a nonempty JSON object")
    parsed: dict[str, str] = {}
    seen_ids: set[str] = set()
    for alias, item_id in data.items():
        if not isinstance(alias, str) or not _ALIAS_RE.fullmatch(alias):
            raise RuntimeError(
                "PLUGGY_ITEMS aliases must be lowercase letters, digits, hyphens, or underscores"
            )
        if not isinstance(item_id, str) or not _UUID_RE.fullmatch(item_id.strip()):
            raise RuntimeError(f"PLUGGY_ITEMS[{alias!r}] must be a valid UUID")
        normalized_id = item_id.strip().lower()
        if normalized_id in seen_ids:
            raise RuntimeError("PLUGGY_ITEMS contains duplicate item UUIDs")
        seen_ids.add(normalized_id)
        parsed[alias] = normalized_id
    return parsed


def _extract_after_cursor(next_value: Any) -> Optional[str]:
    if not isinstance(next_value, str) or not next_value.strip():
        return None
    raw = next_value.strip()
    if raw.startswith("?"):
        qs = parse_qs(raw[1:])
        after = qs.get("after")
        return after[0] if after else None
    if "after=" in raw:
        parsed = urlparse(raw)
        qs = parse_qs(parsed.query)
        after = qs.get("after")
        return after[0] if after else None
    return raw


class PluggyError(RuntimeError):
    """Sanitized Pluggy API error that never echoes secrets."""

    def __init__(self, message: str, status_code: Optional[int] = None, code: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class PluggyClient:
    """Thin authenticated client over Pluggy's REST API scoped to configured items."""

    def __init__(
        self,
        *,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        items: Optional[dict[str, str]] = None,
        base_url: Optional[str] = None,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self._explicit_client_id = client_id
        self._explicit_client_secret = client_secret
        self._explicit_items = dict(items) if items is not None else None
        self._explicit_base_url = base_url
        self._http_client = http_client

        self._auth_lock = threading.Lock()
        self._api_key: Optional[str] = None
        self._api_key_expires_at: float = 0.0

        self._ownership_lock = threading.Lock()
        self._account_owners: dict[str, str] = {}
        self._account_cache_expires_at: float = 0.0
        self._investment_owners: dict[str, str] = {}
        self._investment_cache_expires_at: float = 0.0

    def _base_url(self) -> str:
        url = (
            self._explicit_base_url
            or os.environ.get("PLUGGY_API_BASE_URL")
            or DEFAULT_API_BASE_URL
        ).strip().rstrip("/")
        parsed = urlparse(url)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            raise RuntimeError("PLUGGY_API_BASE_URL must be a valid HTTP(S) URL")
        if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise RuntimeError("PLUGGY_API_BASE_URL must use https for non-local hosts")
        return url

    def _credentials(self) -> tuple[str, str]:
        client_id = (
            self._explicit_client_id
            if self._explicit_client_id is not None
            else os.environ.get("PLUGGY_CLIENT_ID", "")
        ).strip()
        client_secret = (
            self._explicit_client_secret
            if self._explicit_client_secret is not None
            else os.environ.get("PLUGGY_CLIENT_SECRET", "")
        ).strip()
        if not client_id or not client_secret:
            raise RuntimeError("PLUGGY_CLIENT_ID and PLUGGY_CLIENT_SECRET are required")
        return client_id, client_secret

    def configured_items(self) -> dict[str, str]:
        if self._explicit_items is not None:
            return dict(self._explicit_items)
        return parse_items_config(os.environ.get("PLUGGY_ITEMS", ""))

    def validate_config(self) -> None:
        self._base_url()
        self._credentials()
        self.configured_items()

    def _client(self) -> httpx.Client:
        if self._http_client is None:
            self._http_client = httpx.Client(
                timeout=httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0),
                headers={"Accept": "application/json"},
            )
        return self._http_client

    def _get_api_key(self, *, force_refresh: bool = False) -> str:
        now = time.monotonic()
        with self._auth_lock:
            if not force_refresh and self._api_key and now < self._api_key_expires_at:
                return self._api_key
            client_id, client_secret = self._credentials()
            url = f"{self._base_url()}/auth"
            try:
                resp = self._client().post(
                    url,
                    json={"clientId": client_id, "clientSecret": client_secret},
                )
            except httpx.HTTPError as exc:
                raise PluggyError(f"Failed to reach Pluggy auth endpoint: {type(exc).__name__}") from None
            if resp.status_code != 200:
                raise PluggyError(
                    f"Pluggy authentication failed with HTTP {resp.status_code}",
                    status_code=resp.status_code,
                )
            try:
                payload = resp.json()
            except ValueError:
                raise PluggyError("Pluggy auth endpoint returned invalid JSON") from None
            api_key = payload.get("apiKey") if isinstance(payload, dict) else None
            if not isinstance(api_key, str) or not api_key:
                raise PluggyError("Pluggy auth response did not include an apiKey")
            self._api_key = api_key
            self._api_key_expires_at = time.monotonic() + API_KEY_TTL_SECONDS
            return api_key

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url()}{path}"
        cleaned_params = {k: v for k, v in (params or {}).items() if v is not None}

        for attempt in range(2):
            api_key = self._get_api_key(force_refresh=(attempt == 1))
            try:
                resp = self._client().request(
                    method,
                    url,
                    params=cleaned_params or None,
                    json=json_body,
                    headers={"X-API-KEY": api_key},
                )
            except httpx.HTTPError as exc:
                raise PluggyError(
                    f"Pluggy request {method} {path} failed: {type(exc).__name__}"
                ) from None

            if resp.status_code == 401 and attempt == 0:
                continue

            if resp.status_code >= 400:
                code = None
                detail = None
                try:
                    err_payload = resp.json()
                    if isinstance(err_payload, dict):
                        code = err_payload.get("code") or err_payload.get("codeDescription")
                        detail = err_payload.get("message")
                except ValueError:
                    pass
                msg = f"Pluggy API returned HTTP {resp.status_code}"
                if code:
                    msg += f" ({code})"
                if isinstance(detail, str) and detail.strip():
                    msg += f": {detail.strip()[:300]}"
                raise PluggyError(msg, status_code=resp.status_code, code=str(code) if code else None)

            try:
                data = resp.json()
            except ValueError:
                raise PluggyError(f"Pluggy {method} {path} returned invalid JSON") from None
            if not isinstance(data, dict):
                return {"results": data}
            return data

        raise PluggyError("Pluggy authentication retry exhausted", status_code=401)

    def _resolve_connections(self, connection: Optional[str]) -> list[tuple[str, str]]:
        items = self.configured_items()
        if connection is None:
            return sorted(items.items())
        alias = connection.strip().lower()
        if alias not in items:
            available = ", ".join(sorted(items))
            raise ValueError(f"Unknown connection {connection!r}. Configured connections: {available}")
        return [(alias, items[alias])]

    def _ensure_account_owned(self, account_id: str) -> str:
        account_id = _validate_uuid("account_id", account_id).lower()
        now = time.monotonic()
        with self._ownership_lock:
            if now < self._account_cache_expires_at and account_id in self._account_owners:
                return self._account_owners[account_id]
        # Refresh ownership map from configured items.
        mapping: dict[str, str] = {}
        for alias, item_id in self.configured_items().items():
            payload = self._request("GET", "/accounts", params={"itemId": item_id})
            for acct in payload.get("results") or []:
                aid = acct.get("id")
                if isinstance(aid, str):
                    mapping[aid.lower()] = alias
        with self._ownership_lock:
            self._account_owners = mapping
            self._account_cache_expires_at = time.monotonic() + OWNERSHIP_CACHE_TTL_SECONDS
        if account_id not in mapping:
            raise ValueError(
                "account_id does not belong to any configured connection; call list_accounts first"
            )
        return mapping[account_id]

    def _ensure_investment_owned(self, investment_id: str) -> str:
        investment_id = _validate_uuid("investment_id", investment_id).lower()
        now = time.monotonic()
        with self._ownership_lock:
            if now < self._investment_cache_expires_at and investment_id in self._investment_owners:
                return self._investment_owners[investment_id]
        mapping: dict[str, str] = {}
        for alias, item_id in self.configured_items().items():
            page = 1
            while page <= 20:
                payload = self._request(
                    "GET",
                    "/investments",
                    params={"itemId": item_id, "page": page, "pageSize": 500},
                )
                results = payload.get("results") or []
                for inv in results:
                    iid = inv.get("id")
                    if isinstance(iid, str):
                        mapping[iid.lower()] = alias
                total_pages = payload.get("totalPages") or 1
                if page >= total_pages or not results:
                    break
                page += 1
        with self._ownership_lock:
            self._investment_owners = mapping
            self._investment_cache_expires_at = time.monotonic() + OWNERSHIP_CACHE_TTL_SECONDS
        if investment_id not in mapping:
            raise ValueError(
                "investment_id does not belong to any configured connection; call list_investments first"
            )
        return mapping[investment_id]

    @staticmethod
    def _summarize_item(alias: str, item: dict[str, Any]) -> dict[str, Any]:
        connector = item.get("connector") or {}
        error = item.get("error")
        return {
            "connection": alias,
            "item_id": item.get("id"),
            "connector": {
                "id": connector.get("id"),
                "name": connector.get("name"),
                "institution_url": connector.get("institutionUrl"),
                "type": connector.get("type"),
                "is_open_finance": connector.get("isOpenFinance"),
            },
            "status": item.get("status"),
            "execution_status": item.get("executionStatus"),
            "products": item.get("products") or [],
            "created_at": item.get("createdAt"),
            "last_updated_at": item.get("lastUpdatedAt"),
            "next_auto_sync_at": item.get("nextAutoSyncAt"),
            "consent_expires_at": item.get("consentExpiresAt"),
            "error": error,
        }

    @staticmethod
    def _summarize_account(alias: str, acct: dict[str, Any]) -> dict[str, Any]:
        bank_data = acct.get("bankData")
        credit_data = acct.get("creditData")
        summary: dict[str, Any] = {
            "connection": alias,
            "account_id": acct.get("id"),
            "item_id": acct.get("itemId"),
            "type": acct.get("type"),
            "subtype": acct.get("subtype"),
            "name": acct.get("name"),
            "marketing_name": acct.get("marketingName"),
            "number": acct.get("number"),
            "balance": acct.get("balance"),
            "currency_code": acct.get("currencyCode"),
            "updated_at": acct.get("updatedAt"),
        }
        if isinstance(bank_data, dict):
            summary["bank_data"] = {
                "transfer_number": bank_data.get("transferNumber"),
                "closing_balance": bank_data.get("closingBalance"),
                "automatically_invested_balance": bank_data.get("automaticallyInvestedBalance"),
                "overdraft_contracted_limit": bank_data.get("overdraftContractedLimit"),
                "overdraft_used_limit": bank_data.get("overdraftUsedLimit"),
            }
        if isinstance(credit_data, dict):
            summary["credit_data"] = {
                "level": credit_data.get("level"),
                "brand": credit_data.get("brand"),
                "balance_close_date": credit_data.get("balanceCloseDate"),
                "balance_due_date": credit_data.get("balanceDueDate"),
                "available_credit_limit": credit_data.get("availableCreditLimit"),
                "credit_limit": credit_data.get("creditLimit"),
                "minimum_payment": credit_data.get("minimumPayment"),
                "status": credit_data.get("status"),
            }
        return summary

    @staticmethod
    def _summarize_transaction(alias: str, tx: dict[str, Any]) -> dict[str, Any]:
        merchant = tx.get("merchant")
        merchant_info = None
        if isinstance(merchant, dict):
            merchant_info = {
                "name": merchant.get("name"),
                "business_name": merchant.get("businessName"),
                "cnpj": merchant.get("cnpj"),
                "category": merchant.get("category"),
            }
        elif isinstance(merchant, str):
            merchant_info = {"name": merchant}

        cc = tx.get("creditCardMetadata")
        cc_info = None
        if isinstance(cc, dict):
            cc_info = {
                "bill_id": cc.get("billId"),
                "installment_number": cc.get("installmentNumber"),
                "total_installments": cc.get("totalInstallments"),
                "total_amount": cc.get("totalAmount"),
                "purchase_date": cc.get("purchaseDate"),
                "card_number": cc.get("cardNumber"),
            }

        payment_data = tx.get("paymentData")
        payment_info = None
        if isinstance(payment_data, dict):
            payment_info = {
                "payment_method": payment_data.get("paymentMethod"),
                "reason": payment_data.get("reason"),
                "payer_name": (payment_data.get("payer") or {}).get("name")
                if isinstance(payment_data.get("payer"), dict)
                else None,
                "receiver_name": (payment_data.get("receiver") or {}).get("name")
                if isinstance(payment_data.get("receiver"), dict)
                else None,
            }

        return {
            "connection": alias,
            "transaction_id": tx.get("id"),
            "account_id": tx.get("accountId"),
            "date": tx.get("date"),
            "description": tx.get("description"),
            "description_raw": tx.get("descriptionRaw"),
            "amount": tx.get("amount"),
            "amount_in_account_currency": tx.get("amountInAccountCurrency"),
            "currency_code": tx.get("currencyCode"),
            "type": tx.get("type"),
            "status": tx.get("status"),
            "category": tx.get("category"),
            "operation_type": tx.get("operationType"),
            "balance": tx.get("balance"),
            "merchant": merchant_info,
            "credit_card_metadata": cc_info,
            "payment_data": payment_info,
        }

    @staticmethod
    def _summarize_bill(alias: str, account_id: str, bill: dict[str, Any]) -> dict[str, Any]:
        return {
            "connection": alias,
            "account_id": account_id,
            "bill_id": bill.get("id"),
            "due_date": bill.get("dueDate"),
            "total_amount": bill.get("totalAmount"),
            "total_amount_currency_code": bill.get("totalAmountCurrencyCode"),
            "minimum_payment_amount": bill.get("minimumPaymentAmount"),
            "allows_installments": bill.get("allowsInstallments"),
            "finance_charges": bill.get("financeCharges") or [],
        }

    @staticmethod
    def _summarize_investment(alias: str, inv: dict[str, Any]) -> dict[str, Any]:
        return {
            "connection": alias,
            "investment_id": inv.get("id"),
            "item_id": inv.get("itemId"),
            "name": inv.get("name"),
            "code": inv.get("code"),
            "isin": inv.get("isin"),
            "type": inv.get("type"),
            "subtype": inv.get("subtype"),
            "status": inv.get("status"),
            "balance": inv.get("balance"),
            "amount": inv.get("amount"),
            "amount_original": inv.get("amountOriginal"),
            "amount_profit": inv.get("amountProfit"),
            "amount_withdrawal": inv.get("amountWithdrawal"),
            "taxes": inv.get("taxes"),
            "taxes2": inv.get("taxes2"),
            "currency_code": inv.get("currencyCode"),
            "quantity": inv.get("quantity"),
            "value": inv.get("value"),
            "rate": inv.get("rate"),
            "rate_type": inv.get("rateType"),
            "fixed_annual_rate": inv.get("fixedAnnualRate"),
            "annual_rate": inv.get("annualRate"),
            "last_month_rate": inv.get("lastMonthRate"),
            "last_twelve_months_rate": inv.get("lastTwelveMonthsRate"),
            "date": inv.get("date"),
            "issue_date": inv.get("issueDate"),
            "due_date": inv.get("dueDate"),
            "issuer": inv.get("issuer"),
            "institution_name": (inv.get("institution") or {}).get("name")
            if isinstance(inv.get("institution"), dict)
            else None,
        }

    @staticmethod
    def _summarize_investment_tx(alias: str, investment_id: str, tx: dict[str, Any]) -> dict[str, Any]:
        return {
            "connection": alias,
            "investment_id": investment_id,
            "transaction_id": tx.get("id"),
            "type": tx.get("type"),
            "movement_type": tx.get("movementType"),
            "description": tx.get("description"),
            "date": tx.get("date"),
            "trade_date": tx.get("tradeDate"),
            "quantity": tx.get("quantity"),
            "value": tx.get("value"),
            "amount": tx.get("amount"),
            "net_amount": tx.get("netAmount"),
            "expenses": tx.get("expenses"),
        }

    @staticmethod
    def _summarize_loan(alias: str, loan: dict[str, Any]) -> dict[str, Any]:
        return {
            "connection": alias,
            "loan_id": loan.get("id"),
            "item_id": loan.get("itemId"),
            "contract_number": loan.get("contractNumber"),
            "product_name": loan.get("productName"),
            "type": loan.get("type"),
            "date": loan.get("date"),
            "contract_date": loan.get("contractDate"),
            "due_date": loan.get("dueDate"),
            "currency_code": loan.get("currencyCode"),
            "contract_amount": loan.get("contractAmount"),
            "cet": loan.get("CET"),
            "installments": loan.get("installments"),
            "payments": loan.get("payments"),
        }

    def list_connections(self) -> dict[str, Any]:
        connections = []
        for alias, item_id in sorted(self.configured_items().items()):
            item = self._request("GET", f"/items/{item_id}")
            connections.append(self._summarize_item(alias, item))
        return {"connections": connections, "total": len(connections)}

    def list_accounts(
        self,
        connection: Optional[str] = None,
        account_type: Optional[str] = None,
    ) -> dict[str, Any]:
        normalized_type = account_type.strip().upper() if account_type else None
        if normalized_type and normalized_type not in {"BANK", "CREDIT"}:
            raise ValueError("account_type must be 'BANK' or 'CREDIT'")

        accounts = []
        owners: dict[str, str] = {}
        for alias, item_id in self._resolve_connections(connection):
            params: dict[str, Any] = {"itemId": item_id}
            if normalized_type:
                params["type"] = normalized_type
            payload = self._request("GET", "/accounts", params=params)
            for acct in payload.get("results") or []:
                aid = acct.get("id")
                if isinstance(aid, str):
                    owners[aid.lower()] = alias
                accounts.append(self._summarize_account(alias, acct))

        if connection is None and normalized_type is None:
            with self._ownership_lock:
                self._account_owners = owners
                self._account_cache_expires_at = time.monotonic() + OWNERSHIP_CACHE_TTL_SECONDS

        return {"accounts": accounts, "total": len(accounts)}

    def list_transactions(
        self,
        account_id: str,
        *,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        query: Optional[str] = None,
        tx_type: Optional[str] = None,
        bill_id: Optional[str] = None,
        limit: int = 50,
        cursor: Optional[str] = None,
        page: int = 1,
    ) -> dict[str, Any]:
        alias = self._ensure_account_owned(account_id)
        account_uuid = _validate_uuid("account_id", account_id).lower()
        clean_from = _validate_iso_date("date_from", date_from)
        clean_to = _validate_iso_date("date_to", date_to)
        if clean_from and clean_to and clean_from > clean_to:
            raise ValueError("date_from must be on or before date_to")

        normalized_tx_type = tx_type.strip().upper() if tx_type else None
        if normalized_tx_type and normalized_tx_type not in {"DEBIT", "CREDIT"}:
            raise ValueError("tx_type must be 'DEBIT' or 'CREDIT'")

        clean_query = _strip_accents(query.strip()) if query and query.strip() else None

        if bill_id is not None:
            bill_uuid = _validate_uuid("bill_id", bill_id).lower()
            payload = self._request(
                "GET",
                "/transactions",
                params={
                    "accountId": account_uuid,
                    "billId": bill_uuid,
                    "from": clean_from,
                    "to": clean_to,
                    "page": page,
                    "pageSize": min(500, max(limit, 50)),
                },
            )
            raw_items = payload.get("results") or []
            filtered = self._filter_transactions(raw_items, clean_query, normalized_tx_type)
            sliced = [self._summarize_transaction(alias, tx) for tx in filtered[:limit]]
            total_pages = payload.get("totalPages") or 1
            return {
                "connection": alias,
                "account_id": account_uuid,
                "transactions": sliced,
                "returned": len(sliced),
                "page": page,
                "total_pages": total_pages,
                "has_more": page < total_pages or len(filtered) > limit,
                "next_cursor": None,
            }

        # Use /v2/transactions with cursor-based pagination.
        collected: list[dict[str, Any]] = []
        current_cursor = cursor.strip() if isinstance(cursor, str) and cursor.strip() else None
        next_cursor: Optional[str] = None
        pages_scanned = 0
        max_pages_to_scan = 5 if (clean_query or normalized_tx_type) else 1

        while pages_scanned < max_pages_to_scan:
            params: dict[str, Any] = {
                "accountId": account_uuid,
                "dateFrom": clean_from,
                "dateTo": clean_to,
                "after": current_cursor,
            }
            payload = self._request("GET", "/v2/transactions", params=params)
            raw_items = payload.get("results") or []
            pages_scanned += 1
            next_cursor = _extract_after_cursor(payload.get("next"))

            filtered = self._filter_transactions(raw_items, clean_query, normalized_tx_type)
            for tx in filtered:
                collected.append(self._summarize_transaction(alias, tx))
                if len(collected) >= limit:
                    break

            if len(collected) >= limit or not next_cursor or next_cursor == current_cursor or not raw_items:
                break
            current_cursor = next_cursor

        return {
            "connection": alias,
            "account_id": account_uuid,
            "transactions": collected,
            "returned": len(collected),
            "has_more": next_cursor is not None,
            "next_cursor": next_cursor,
        }

    @staticmethod
    def _filter_transactions(
        items: list[dict[str, Any]],
        normalized_query: Optional[str],
        tx_type: Optional[str],
    ) -> list[dict[str, Any]]:
        out = []
        for tx in items:
            if tx_type and str(tx.get("type") or "").upper() != tx_type:
                continue
            if normalized_query:
                merchant = tx.get("merchant")
                merchant_parts = []
                if isinstance(merchant, dict):
                    merchant_parts.extend(
                        str(merchant.get(k) or "") for k in ("name", "businessName", "category")
                    )
                elif isinstance(merchant, str):
                    merchant_parts.append(merchant)
                haystack = " ".join(
                    [
                        str(tx.get("description") or ""),
                        str(tx.get("descriptionRaw") or ""),
                        str(tx.get("category") or ""),
                        *merchant_parts,
                    ]
                )
                if normalized_query not in _strip_accents(haystack):
                    continue
            out.append(tx)
        return out

    def list_credit_card_bills(
        self,
        account_id: str,
        *,
        page: int = 1,
        limit: int = 20,
    ) -> dict[str, Any]:
        alias = self._ensure_account_owned(account_id)
        account_uuid = _validate_uuid("account_id", account_id).lower()
        payload = self._request(
            "GET",
            "/bills",
            params={"accountId": account_uuid, "page": page, "pageSize": limit},
        )
        bills = [
            self._summarize_bill(alias, account_uuid, bill)
            for bill in (payload.get("results") or [])[:limit]
        ]
        total_pages = payload.get("totalPages") or 1
        return {
            "connection": alias,
            "account_id": account_uuid,
            "bills": bills,
            "returned": len(bills),
            "page": page,
            "total_pages": total_pages,
            "has_more": page < total_pages,
        }

    def list_investments(
        self,
        connection: Optional[str] = None,
        *,
        investment_type: Optional[str] = None,
        page: int = 1,
        limit: int = 50,
    ) -> dict[str, Any]:
        normalized_type = investment_type.strip().upper() if investment_type else None
        investments = []
        owners: dict[str, str] = {}
        has_more = False

        for alias, item_id in self._resolve_connections(connection):
            payload = self._request(
                "GET",
                "/investments",
                params={"itemId": item_id, "page": page, "pageSize": limit},
            )
            results = payload.get("results") or []
            total_pages = payload.get("totalPages") or 1
            if page < total_pages:
                has_more = True
            for inv in results:
                iid = inv.get("id")
                if isinstance(iid, str):
                    owners[iid.lower()] = alias
                if normalized_type and str(inv.get("type") or "").upper() != normalized_type:
                    continue
                investments.append(self._summarize_investment(alias, inv))

        if connection is None and normalized_type is None and page == 1 and not has_more:
            with self._ownership_lock:
                self._investment_owners = owners
                self._investment_cache_expires_at = time.monotonic() + OWNERSHIP_CACHE_TTL_SECONDS

        return {
            "investments": investments[:limit],
            "returned": min(len(investments), limit),
            "page": page,
            "has_more": has_more or len(investments) > limit,
        }

    def list_investment_transactions(
        self,
        investment_id: str,
        *,
        page: int = 1,
        limit: int = 50,
    ) -> dict[str, Any]:
        alias = self._ensure_investment_owned(investment_id)
        inv_uuid = _validate_uuid("investment_id", investment_id).lower()
        payload = self._request(
            "GET",
            f"/investments/{inv_uuid}/transactions",
            params={"page": page, "pageSize": limit},
        )
        txs = [
            self._summarize_investment_tx(alias, inv_uuid, tx)
            for tx in (payload.get("results") or [])[:limit]
        ]
        total_pages = payload.get("totalPages") or 1
        return {
            "connection": alias,
            "investment_id": inv_uuid,
            "transactions": txs,
            "returned": len(txs),
            "page": page,
            "total_pages": total_pages,
            "has_more": page < total_pages,
        }

    def list_loans(
        self,
        connection: Optional[str] = None,
        *,
        page: int = 1,
        limit: int = 50,
    ) -> dict[str, Any]:
        loans = []
        has_more = False
        for alias, item_id in self._resolve_connections(connection):
            payload = self._request(
                "GET",
                "/loans",
                params={"itemId": item_id, "page": page, "pageSize": limit},
            )
            results = payload.get("results") or []
            total_pages = payload.get("totalPages") or 1
            if page < total_pages:
                has_more = True
            for loan in results:
                loans.append(self._summarize_loan(alias, loan))
        return {
            "loans": loans[:limit],
            "returned": min(len(loans), limit),
            "page": page,
            "has_more": has_more or len(loans) > limit,
        }

    def get_portfolio_summary(self, connection: Optional[str] = None) -> dict[str, Any]:
        today = datetime.now(timezone.utc).date()
        horizon = today + timedelta(days=90)

        resolved = self._resolve_connections(connection)
        connections_summary = []
        bank_cash_by_currency: dict[str, float] = {}
        credit_balance_by_currency: dict[str, float] = {}
        investments_by_type: dict[str, dict[str, Any]] = {}
        upcoming_maturities: list[dict[str, Any]] = []
        accounts_list = []
        total_investments_by_currency: dict[str, float] = {}
        total_loans_count = 0

        for alias, item_id in resolved:
            item = self._request("GET", f"/items/{item_id}")
            connections_summary.append(self._summarize_item(alias, item))

            acct_payload = self._request("GET", "/accounts", params={"itemId": item_id})
            for acct in acct_payload.get("results") or []:
                summary = self._summarize_account(alias, acct)
                accounts_list.append(summary)
                currency = str(acct.get("currencyCode") or "BRL")
                balance = acct.get("balance")
                if isinstance(balance, (int, float)):
                    if acct.get("type") == "CREDIT":
                        credit_balance_by_currency[currency] = round(
                            credit_balance_by_currency.get(currency, 0.0) + float(balance), 2
                        )
                    else:
                        bank_cash_by_currency[currency] = round(
                            bank_cash_by_currency.get(currency, 0.0) + float(balance), 2
                        )

            inv_payload = self._request(
                "GET", "/investments", params={"itemId": item_id, "page": 1, "pageSize": 500}
            )
            for inv in inv_payload.get("results") or []:
                inv_type = str(inv.get("type") or "OTHER")
                currency = str(inv.get("currencyCode") or "BRL")
                bal = inv.get("balance")
                bal_num = float(bal) if isinstance(bal, (int, float)) else 0.0
                bucket = investments_by_type.setdefault(
                    inv_type, {"count": 0, "balance_by_currency": {}}
                )
                bucket["count"] += 1
                bucket["balance_by_currency"][currency] = round(
                    bucket["balance_by_currency"].get(currency, 0.0) + bal_num, 2
                )
                total_investments_by_currency[currency] = round(
                    total_investments_by_currency.get(currency, 0.0) + bal_num, 2
                )
                due = _parse_iso_date_prefix(inv.get("dueDate"))
                if due and today <= due <= horizon:
                    upcoming_maturities.append(
                        {
                            "connection": alias,
                            "investment_id": inv.get("id"),
                            "name": inv.get("name"),
                            "type": inv_type,
                            "issuer": inv.get("issuer"),
                            "due_date": due.isoformat(),
                            "days_to_maturity": (due - today).days,
                            "balance": inv.get("balance"),
                            "currency_code": currency,
                        }
                    )

            loan_payload = self._request(
                "GET", "/loans", params={"itemId": item_id, "page": 1, "pageSize": 100}
            )
            total_loans_count += len(loan_payload.get("results") or [])

        upcoming_maturities.sort(key=lambda entry: entry["due_date"])

        return {
            "as_of_utc": datetime.now(timezone.utc).isoformat(),
            "connections": connections_summary,
            "totals": {
                "bank_cash_by_currency": bank_cash_by_currency,
                "credit_card_balance_by_currency": credit_balance_by_currency,
                "investments_by_currency": total_investments_by_currency,
                "loans_count": total_loans_count,
            },
            "investments_by_type": investments_by_type,
            "upcoming_maturities_90d": upcoming_maturities,
            "accounts": accounts_list,
        }

    def trigger_sync(self, connection: str) -> dict[str, Any]:
        resolved = self._resolve_connections(connection)
        alias, item_id = resolved[0]
        item = self._request("PATCH", f"/items/{item_id}", json_body={})
        return {
            "triggered": True,
            "connection": self._summarize_item(alias, item),
        }
