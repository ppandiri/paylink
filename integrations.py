"""Provider transport and accounting adapter contract."""
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from typing import Protocol
from urllib.parse import urlencode

import requests
import simplejson
from flask import current_app

from storage import now


class ProviderError(Exception):
    def __init__(self, provider, status=0, code=""):
        super().__init__(f"{provider}_{status}" + (f"_{code}" if code else ""))
        self.status = status
        self.code = code


class ReviewRequired(Exception):
    pass


def minor(value):
    try:
        cents = Decimal(str(value)) * 100
        if cents.is_finite() and abs(cents) <= 999999999 and cents == cents.to_integral_value():
            return int(cents)
    except DecimalException:
        pass
    raise ValueError("Invalid monetary value")


def major(cents):
    return Decimal(cents).scaleb(-2)


def call(provider, method, url, *, payload=None, **kwargs):
    headers = {"Accept": "application/json", **kwargs.pop("headers", {})}
    if payload is not None:
        headers["Content-Type"] = "application/json"
        kwargs["data"] = simplejson.dumps(payload)
    try:
        response = requests.request(method, url, headers=headers, timeout=(4, 10),
                                    allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise ProviderError(provider) from None
    if not 200 <= response.status_code < 300:
        code = ""
        if provider == "qbo_oauth" and response.status_code == 400:
            try:
                if response.json().get("error") == "invalid_grant":
                    code = "invalid_grant"
            except (ValueError, AttributeError):
                pass
        raise ProviderError(provider, response.status_code, code)
    try:
        body = simplejson.loads(response.content, use_decimal=True) if response.content else {}
    except ValueError:
        raise ProviderError(provider, 502, "invalid_response") from None
    return body, response.headers


@dataclass(frozen=True)
class Invoice:
    id: str
    customer: str
    description: str
    cents: int
    currency: str
    recipient: str | None
    sent: bool


class AccountingAdapter(Protocol):
    capabilities: frozenset[str]

    def invoice(self, invoice_id: str) -> Invoice | None: ...
    def outstanding(self, page: int) -> list[Invoice]: ...
    def customer(self, customer_id: str) -> dict: ...
    def record_payment(self, invoice_id: str, customer_id: str, cents: int,
                       currency: str, reference: str, request_id: str) -> str: ...
    def payment(self, payment_id: str) -> dict: ...


class QuickBooks:
    capabilities = frozenset({"oauth", "invoice_poll", "invoice_webhook", "email_link", "linked_payment"})
    oauth_url = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"

    def __init__(self, realm, access, environment):
        if not str(realm).isascii() or not str(realm).isdigit():
            raise ValueError("Invalid realm")
        host = "quickbooks.api.intuit.com" if environment == "production" else "sandbox-quickbooks.api.intuit.com"
        self.base = f"https://{host}/v3/company/{realm}"
        self.headers = {"Authorization": f"Bearer {access}"}

    @staticmethod
    def authorize(state):
        cfg = current_app.config
        return "https://appcenter.intuit.com/connect/oauth2?" + urlencode({
            "client_id": cfg["QBO_CLIENT_ID"], "redirect_uri": cfg["QBO_REDIRECT_URI"],
            "response_type": "code", "scope": "com.intuit.quickbooks.accounting", "state": state,
        })

    @classmethod
    def token(cls, **fields):
        cfg = current_app.config
        data, _ = call("qbo_oauth", "POST", cls.oauth_url, data=fields,
                       auth=(cfg["QBO_CLIENT_ID"], cfg["QBO_CLIENT_SECRET"]))
        try:
            return {"access": data["access_token"], "refresh": data["refresh_token"],
                    "expires": now() + int(data["expires_in"])}
        except (KeyError, TypeError, ValueError):
            raise ProviderError("qbo_oauth", 502, "invalid_response") from None

    @staticmethod
    def revoke(refresh):
        cfg = current_app.config
        call("qbo_oauth", "POST", "https://developer.api.intuit.com/v2/oauth2/tokens/revoke",
             payload={"token": refresh}, auth=(cfg["QBO_CLIENT_ID"], cfg["QBO_CLIENT_SECRET"]))

    def request(self, method, path, **kwargs):
        headers = self.headers | kwargs.pop("headers", {})
        return call("qbo", method, self.base + path, headers=headers, **kwargs)[0]

    @staticmethod
    def normalize(raw):
        return Invoice(
            str(raw["Id"]), str(raw["CustomerRef"]["value"]),
            f"Invoice {raw.get('DocNumber') or raw['Id']}"[:160],
            minor(raw["Balance"]), raw.get("CurrencyRef", {}).get("value", "USD"),
            raw.get("BillEmail", {}).get("Address"), raw.get("EmailStatus") == "EmailSent",
        )

    def raw_invoice(self, invoice_id):
        if not invoice_id.isascii() or not invoice_id.isdigit():
            raise ValueError("Invalid invoice ID")
        try:
            raw = self.request("GET", f"/invoice/{invoice_id}")["Invoice"]
        except ProviderError as exc:
            if exc.status == 404:
                return None
            raise
        return raw

    def invoice(self, invoice_id):
        raw = self.raw_invoice(invoice_id)
        return self.normalize(raw) if raw else None

    def find_sent_invoice(self, number, email, total):
        if not number or len(number) > 21 or not number.isprintable():
            return None
        escaped = number.replace("\\", "\\\\").replace("'", "\\'")
        result = self.request("GET", "/query", params={
            "query": f"SELECT * FROM Invoice WHERE DocNumber = '{escaped}' MAXRESULTS 2",
        })
        rows = result.get("QueryResponse", {}).get("Invoice", [])
        if len(rows) != 1:
            return None
        raw = rows[0]
        invoice = self.normalize(raw)
        if (invoice.sent and raw.get("DocNumber") == number and invoice.recipient
                and invoice.recipient.casefold() == email.casefold() and minor(raw["TotalAmt"]) == total
                and invoice.cents > 0 and invoice.currency in {"USD", "CAD"}):
            return invoice
        return None

    def update_invoice_message(self, invoice_id, sync_token, message):
        return self.request("POST", "/invoice", payload={
            "Id": invoice_id, "SyncToken": sync_token, "sparse": True,
            "CustomerMemo": {"value": message},
        })["Invoice"]

    def send_invoice(self, invoice_id, recipient):
        if not invoice_id.isascii() or not invoice_id.isdigit():
            raise ValueError("Invalid invoice ID")
        return self.request("POST", f"/invoice/{invoice_id}/send", params={"sendTo": recipient},
                            headers={"Content-Type": "application/octet-stream"}, data=b"")["Invoice"]

    def find_payment(self, invoice_id, reference):
        raw = self.raw_invoice(invoice_id)
        if not raw:
            return None
        for link in raw.get("LinkedTxn", []):
            if link.get("TxnType") == "Payment":
                row = self.payment(str(link["TxnId"]))
                if row.get("PaymentRefNum") == reference:
                    return str(row["Id"])
        return None

    def outstanding(self, page):
        start = (page - 1) * 100 + 1
        raw = self.request("GET", "/query", params={
            "query": f"SELECT * FROM Invoice WHERE Balance > '0' ORDERBY TxnDate STARTPOSITION {start} MAXRESULTS 100"
        })
        return [self.normalize(row) for row in raw.get("QueryResponse", {}).get("Invoice", [])]

    def customer(self, customer_id):
        if not customer_id.isascii() or not customer_id.isdigit():
            raise ValueError("Invalid customer ID")
        return self.request("GET", f"/customer/{customer_id}")["Customer"]

    def record_payment(self, invoice_id, customer_id, cents, currency, reference, request_id):
        amount = major(cents)
        payload = {
            "CustomerRef": {"value": customer_id}, "TotalAmt": amount,
            "PaymentRefNum": reference,
            "Line": [{"Amount": amount, "LinkedTxn": [{"TxnId": invoice_id, "TxnType": "Invoice"}]}],
        }
        # In single-currency companies CurrencyRef may be omitted by Intuit.
        if currency != "USD":
            payload["CurrencyRef"] = {"value": currency}
        return str(self.request("POST", "/payment", params={"requestid": request_id},
                                payload=payload)["Payment"]["Id"])

    def payment(self, payment_id):
        if not payment_id.isascii() or not payment_id.isdigit():
            raise ValueError("Invalid payment ID")
        return self.request("GET", f"/payment/{payment_id}")["Payment"]


ADAPTERS = {"quickbooks": QuickBooks}
