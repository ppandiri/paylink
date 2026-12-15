"""Payment state and accounting orchestration independent of provider routes."""
import uuid
from datetime import datetime

from flask import current_app

from integrations import ADAPTERS, ProviderError, ReviewRequired
from processors import Finix
from revenue import effective, estimate, latest
from security import decrypt, dump, encrypt, new_key
from storage import audit, enqueue, now


class PaymentError(Exception):
    def __init__(self, code, status=409):
        self.code = code
        self.status = status


def merchant_lock(conn, merchant):
    return conn.execute("SELECT * FROM merchants WHERE id=?" + conn.lock, (merchant,)).fetchone()


def adapter(conn, merchant, name, external=None, force_refresh=False):
    cfg = current_app.config
    row = conn.execute("SELECT * FROM connections WHERE merchant=? AND adapter=?",
                       (merchant, name)).fetchone()
    if not row or row["status"] != "connected" or (external and row["external_key"] != external):
        raise PaymentError("accounting_disconnected")
    auth = decrypt(row["credentials"])
    cls = ADAPTERS[name]
    if force_refresh or auth["expires"] <= now() + 60:
        try:
            auth = cls.token(grant_type="refresh_token", refresh_token=auth["refresh"]) | {"realm": auth["realm"]}
        except ProviderError as exc:
            if exc.code == "invalid_grant":
                conn.execute("UPDATE connections SET status='action_required' WHERE merchant=? AND adapter=?",
                             (merchant, name))
                audit(conn, merchant, "reauthorization_required", name)
                raise PaymentError("accounting_reauthorization_required") from None
            raise
        conn.execute("UPDATE connections SET credentials=? WHERE merchant=? AND adapter=?",
                     (encrypt(auth), merchant, name))
    return cls(auth["realm"], auth["access"], cfg["QBO_ENVIRONMENT"])


def read_invoice(conn, payment):
    return accounting_call(conn, payment, "invoice", payment["invoice_id"])


def accounting_call(conn, payment, method, *args):
    keys = payment["merchant"], payment["adapter"], payment["external_key"]
    client = adapter(conn, *keys)
    try:
        return getattr(client, method)(*args)
    except ProviderError as exc:
        if exc.status != 401:
            raise
    return getattr(adapter(conn, *keys, force_refresh=True), method)(*args)


def processor(conn, merchant, *, initiating=False):
    cfg = current_app.config
    if cfg["PAYLINK_MODE"] == "demo" or (
        initiating and cfg["PAYLINK_MODE"] == "production" and not cfg["LIVE_PAYMENTS_ENABLED"]
    ):
        raise PaymentError("processing_disabled", 503)
    row = conn.execute("SELECT * FROM processors WHERE merchant=?", (merchant,)).fetchone()
    if not row or not row["provider_merchant"] or (initiating and row["status"] != "APPROVED"):
        raise PaymentError("processor_unavailable", 503)
    return Finix(), row


def payment_url(public_key):
    return current_app.config["PUBLIC_BASE_URL"] + "/p/" + public_key


def event(conn, payment, kind, reference):
    enqueue(conn, payment["merchant"], "outbound", payment["id"],
            f"out:{kind}:{reference}", data=dump({"type": kind, "payment_id": payment["id"],
                                                  "reference": reference}))


def create_request(conn, merchant, cents, currency, description, *, connection=None,
                   invoice=None, reference=None, expires=None):
    payment_id = str(uuid.uuid4())
    token = new_key()
    conn.execute(
        "INSERT INTO payment_requests(id,public_key,merchant,adapter,external_key,invoice_id,customer_id,"
        "external_reference,description,cents,currency,status,created,expires) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (payment_id, token, merchant, connection["adapter"] if connection else None,
         connection["external_key"] if connection else None, invoice.id if invoice else None,
         invoice.customer if invoice else None, reference, description, cents, currency, "open", now(), expires),
    )
    audit(conn, merchant, "payment_request_created", payment_id)
    row = conn.execute("SELECT * FROM payment_requests WHERE id=?", (payment_id,)).fetchone()
    event(conn, row, "payment.requested", payment_id)
    return row


def active_checkout(conn, payment):
    return conn.execute("SELECT * FROM checkout_sessions WHERE payment=? AND status IN ('active','review')",
                        (payment["id"],)).fetchone()


def checkout_processor(conn, merchant):
    client, local = processor(conn, merchant["id"], initiating=True)
    remote = client.merchant(local["provider_merchant"])
    if client.status(remote) != "APPROVED":
        conn.execute("UPDATE processors SET status=? WHERE merchant=?", (client.status(remote), merchant["id"]))
        raise PaymentError("processor_unavailable", 503)
    price = effective(conn, merchant["id"])
    offered = latest(conn, merchant["id"])
    if not local["profile_id"] or remote.get("merchant_profile") != local["profile_id"]:
        raise PaymentError("merchant_pricing_not_active", 503)
    priced = bool(price and offered and price["id"] == offered["id"] and price["fee_profile"] and
                  client.fee_profile(local["profile_id"]) == price["fee_profile"])
    sandbox_test = (
        not priced and price is None and offered and offered["accepted"] and client.sandbox and
        current_app.config["PAYLINK_MODE"] == "sandbox" and remote.get("processor") == "DUMMY_V1" and
        merchant["id"] == current_app.config["FINIX_SANDBOX_TEST_MERCHANT"]
    )
    if not priced and not sandbox_test:
        raise PaymentError("merchant_pricing_not_active", 503)
    return client, local, offered, priced


def initialize_checkout(conn, payment, merchant):
    if payment["status"] != "open" or (payment["expires"] and payment["expires"] <= now()):
        raise PaymentError("payment_unavailable")
    active = active_checkout(conn, payment)
    if payment["adapter"]:
        invoice = read_invoice(conn, payment)
        if not invoice or invoice.cents <= 0:
            if not active:
                conn.execute("UPDATE payment_requests SET status='closed' WHERE id=?", (payment["id"],))
            raise PaymentError("invoice_no_longer_due")
        if invoice.customer != payment["customer_id"] or invoice.currency != payment["currency"]:
            raise PaymentError("invoice_identity_changed")
        if invoice.cents != payment["cents"]:
            if active:
                raise PaymentError("invoice_changed_during_checkout")
            conn.execute("UPDATE payment_requests SET cents=? WHERE id=?", (invoice.cents, payment["id"]))
            payment = dict(payment) | {"cents": invoice.cents}
    if current_app.config["PAYLINK_MODE"] == "demo":
        if payment["adapter"]:
            raise PaymentError("processing_disabled")
        persist_payment(conn, payment, None, "demo_" + new_key(), "demo", "paid")
        return None
    client, local, offered, priced = checkout_processor(conn, merchant)
    if active:
        if active["status"] == "active" and active["expires"] > now() + 10:
            return decrypt(active["token"])
        raise PaymentError("checkout_already_in_progress")
    minutes = min(15, (payment["expires"] - now()) // 60) if payment["expires"] else 15
    if minutes < 1:
        raise PaymentError("payment_unavailable")
    methods = ["PAYMENT_CARD"]
    if priced and merchant["allow_ach"] and payment["currency"] == "USD":
        # ACH permission is opted in only after an operator verifies the merchant's underwriting.
        methods.append("BANK_ACCOUNT")
    identifier = uuid.uuid4().hex
    row = client.checkout(local["provider_merchant"], payment, methods, minutes)
    expiry = int(datetime.fromisoformat(row["link_expires_at"]).timestamp())
    if not now() < expiry <= now() + minutes * 60 + 30:
        raise ReviewRequired("finix_checkout_expiration_mismatch")
    conn.execute(
        "INSERT INTO checkout_sessions(id,merchant,payment,provider_link,token,pricing_id,method,status,"
        "cents,currency,created,expires,pricing_verified) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (identifier, merchant["id"], payment["id"], row["id"], encrypt(row["link_url"]), offered["id"],
         "card_ach" if len(methods) == 2 else "card", "active", payment["cents"], payment["currency"], now(), expiry,
         int(priced)),
    )
    if not priced:
        audit(conn, merchant["id"], "sandbox_checkout_without_custom_pricing", identifier)
    enqueue(conn, merchant["id"], "checkout_reconcile", identifier, "checkout:" + identifier, delay=60)
    return row["link_url"]


def persist_payment(conn, payment, checkout, provider_id, method, state):
    merchant = payment["merchant"]
    tx_id = str(uuid.uuid4())
    price_id = checkout["pricing_id"] if checkout and checkout["pricing_verified"] else None
    cents = checkout["cents"] if checkout else payment["cents"]
    currency = checkout["currency"] if checkout else payment["currency"]
    estimates = (None, None, None)
    if price_id:
        price = conn.execute("SELECT * FROM pricing WHERE merchant=? AND id=?", (merchant, price_id)).fetchone()
        estimates = estimate(price, cents, method)
    conn.execute(
        "INSERT INTO transactions(id,merchant,payment,checkout,provider_id,method,cents,currency,status,"
        "pricing_id,estimated_fee,estimated_cost,estimated_residual,created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tx_id, merchant, payment["id"], checkout["id"] if checkout else None, provider_id, method,
         cents, currency, state, price_id, *estimates, now()),
    )
    if checkout:
        conn.execute("UPDATE checkout_sessions SET status='consumed',token=NULL WHERE id=?", (checkout["id"],))
    set_transaction_state(conn, payment, tx_id, state, method)
    return tx_id


def set_transaction_state(conn, payment, tx_id, state, method):
    conn.execute("UPDATE transactions SET status=? WHERE id=?", (state, tx_id))
    conn.execute("UPDATE payment_requests SET status=? WHERE id=?", (state, payment["id"]))
    merchant = payment["merchant"]
    audit(conn, merchant, "payment_" + state, tx_id)
    event(conn, payment, "payment." + state, tx_id)
    if state == "paid" and method != "demo":
        if payment["adapter"]:
            enqueue(conn, merchant, "accounting", tx_id, "accounting:" + tx_id)
        enqueue(conn, merchant, "fees", tx_id, "fees:" + tx_id, delay=60)
    if state == "returned":
        audit(conn, merchant, "accounting_adjustment_required", tx_id)


def verify_payment(conn, merchant, checkout, raw, client, remote_id):
    if (type(raw.get("amount")) is not int or raw["amount"] != checkout["cents"] or
            raw.get("currency") != checkout["currency"] or raw.get("type") != "DEBIT" or
            raw.get("merchant") != remote_id):
        raise ReviewRequired("finix_transfer_amount_currency_or_merchant_mismatch")
    provider_id = client.identifier(raw["id"])
    payment = conn.execute("SELECT * FROM payment_requests WHERE merchant=? AND id=?",
                           (merchant, checkout["payment"])).fetchone()
    state = {
        "SUCCEEDED": "paid", "PENDING": "pending", "UNKNOWN": "pending", "RETURNED": "returned",
        "FAILED": "failed", "CANCELED": "failed",
    }.get(raw.get("state"))
    if not state:
        raise ReviewRequired("unknown_finix_transfer_state")
    existing = conn.execute("SELECT * FROM transactions WHERE checkout=?", (checkout["id"],)).fetchone()
    if existing and existing["provider_id"] != provider_id:
        raise ReviewRequired("multiple_transfers_for_checkout")
    if existing:
        old = existing["status"]
        if (old == "pending" and state != old) or (old == "paid" and state == "returned"):
            set_transaction_state(conn, payment, existing["id"], state, existing["method"])
        return existing["id"]
    if state == "failed":
        return None
    if payment["status"] != "open" or checkout["status"] not in {"active", "review"}:
        raise ReviewRequired("late_or_duplicate_finix_payment")
    method = client.method(raw)
    if method == "ach" and checkout["method"] != "card_ach":
        raise ReviewRequired("unexpected_ach_transfer")
    tx_id = persist_payment(conn, payment, checkout, provider_id, method, state)
    if method == "ach" or state == "pending":
        enqueue(conn, merchant, "transfer", tx_id, "transfer:" + tx_id, delay=600)
    return tx_id
