"""Durable jobs and reconciliation. Run with `flask --app app worker`."""
import logging
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from urllib.parse import urlsplit

import simplejson
from flask import current_app

from integrations import ProviderError, QuickBooks, ReviewRequired, call, major, minor
from payments import (
    PaymentError, accounting_call, active_checkout, checkout_processor, create_request, event, merchant_lock,
    payment_url, processor, read_invoice, set_transaction_state, verify_payment,
)
from processors import Finix
from revenue import apply_price, effective
from security import decrypt, dump, signature, valid_email
from storage import audit, db, enqueue, now

INVOICE_PAYMENT_LABEL = "Pay securely with Magnus: "


def poll(conn, merchant, job):
    connection = conn.execute("SELECT * FROM connections WHERE merchant=? AND adapter='quickbooks'",
                              (merchant["id"],)).fetchone()
    if not connection or connection["status"] != "connected":
        return
    page = int(job["data"])
    if page == 1:
        conn.execute("UPDATE connections SET scout_after=? WHERE merchant=? AND adapter='quickbooks'",
                     (now() + 300, merchant["id"]))
        open_rows = conn.execute(
            "SELECT invoice_id FROM payment_requests WHERE merchant=? AND adapter='quickbooks' AND status='open'",
            (merchant["id"],),
        ).fetchall()
        for row in open_rows:
            invoice_id = row["invoice_id"]
            enqueue(conn, merchant["id"], "invoice", invoice_id, f"{job['job_key']}:open:{invoice_id}")
    rows = accounting_call(conn, connection, "outstanding", page)
    for invoice in rows:
        if invoice.cents > 0 and (invoice.sent or merchant["invoice_message_opt_in"]):
            enqueue(conn, merchant["id"], "invoice", invoice.id, f"{job['job_key']}:{invoice.id}")
    if len(rows) == 100:
        enqueue(conn, merchant["id"], "poll", str(page + 1), f"{job['job_key']}:next", data=str(page + 1))


def apply_invoice(conn, merchant, job):
    connection = conn.execute("SELECT * FROM connections WHERE merchant=? AND adapter='quickbooks'",
                              (merchant["id"],)).fetchone()
    if not connection or connection["status"] != "connected":
        return
    invoice = accounting_call(conn, connection, "invoice", job["subject"])
    row = conn.execute(
        "SELECT * FROM payment_requests WHERE merchant=? AND adapter=? AND external_key=? AND invoice_id=?",
        (merchant["id"], connection["adapter"], connection["external_key"], job["subject"]),
    ).fetchone()
    if not invoice or invoice.cents <= 0:
        if row and row["status"] == "open" and not active_checkout(conn, row):
            conn.execute("UPDATE payment_requests SET status='closed' WHERE id=?", (row["id"],))
        return
    if not (invoice.sent or merchant["invoice_message_opt_in"]) or invoice.currency not in {"USD", "CAD"}:
        return
    if row:
        if row["status"] == "open" and not active_checkout(conn, row):
            if row["currency"] != invoice.currency or row["customer_id"] != invoice.customer:
                raise ReviewRequired("invoice_identity_changed")
            conn.execute("UPDATE payment_requests SET cents=?,description=? WHERE id=?",
                         (invoice.cents, invoice.description, row["id"]))
    else:
        row = create_request(conn, merchant["id"], invoice.cents, invoice.currency, invoice.description,
                             connection=connection, invoice=invoice)
    enabled = conn.execute("SELECT status FROM processors WHERE merchant=?", (merchant["id"],)).fetchone()
    if row["status"] == "open" and merchant["invoice_message_opt_in"]:
        enqueue(conn, merchant["id"], "invoice_message", row["id"], "message:" + job["job_key"])
    elif row["status"] == "open" and merchant["email_opt_in"] and enabled and enabled["status"] == "APPROVED" and effective(conn, merchant["id"]):
        enqueue(conn, merchant["id"], "email", row["id"], "email:" + row["id"])


def scoped(conn, table, merchant, subject):
    # Table names are passed by internal job handlers only.
    return conn.execute(f"SELECT * FROM {table} WHERE merchant=? AND id=?", (merchant, subject)).fetchone()


def invoice_for_message(conn, payment):
    raw = accounting_call(conn, payment, "raw_invoice", payment["invoice_id"])
    if not raw:
        raise ReviewRequired("invoice_missing")
    invoice = QuickBooks.normalize(raw)
    if (invoice.id != payment["invoice_id"] or invoice.customer != payment["customer_id"]
            or invoice.currency != payment["currency"] or invoice.cents <= 0):
        raise ReviewRequired("invoice_message_ineligible")
    return raw, invoice


def invoice_message_text(raw, payment):
    memo = raw.get("CustomerMemo", {}).get("value") or ""
    link = INVOICE_PAYMENT_LABEL + payment_url(payment["public_key"])
    existing = re.compile("^" + re.escape(INVOICE_PAYMENT_LABEL) + r"https://[^/\s]+/p/"
                          + re.escape(payment["public_key"]) + "$")
    lines = memo.splitlines()
    own_lines = [line for line in lines if line == link or existing.fullmatch(line)]
    if own_lines == [link]:
        return memo
    original = "\n".join(line for line in lines if line not in own_lines) if own_lines else memo
    result = (original + ("" if original.endswith("\n") else "\n") if original else "") + link
    if len(result.encode("utf-16-le")) // 2 > 1000:
        raise ReviewRequired("invoice_message_too_long")
    return result


def publish_invoice_message(conn, merchant, job):
    payment = scoped(conn, "payment_requests", merchant["id"], job["subject"])
    if not payment or payment["status"] != "open" or not merchant["invoice_message_opt_in"]:
        return
    checkout_processor(conn, merchant)
    raw, invoice = invoice_for_message(conn, payment)
    message = invoice_message_text(raw, payment)
    if message != (raw.get("CustomerMemo", {}).get("value") or ""):
        updated = accounting_call(conn, payment, "update_invoice_message", invoice.id, raw["SyncToken"], message)
        if str(updated.get("Id")) != invoice.id or updated.get("CustomerMemo", {}).get("value") != message:
            raise ReviewRequired("invoice_message_update_unverified")
        audit(conn, merchant["id"], "invoice_message_added", payment["id"])
    conn.execute(
        "INSERT INTO invoice_messages VALUES (?,?) ON CONFLICT(payment) DO UPDATE SET status=excluded.status "
        "WHERE excluded.status='sent'",
        (payment["id"], "sent" if invoice.sent else "ready"),
    )


def prepare_invoice_send(conn, merchant, job):
    payment = scoped(conn, "payment_requests", merchant["id"], job["subject"])
    if not payment or payment["status"] != "open" or not merchant["invoice_message_opt_in"]:
        return
    checkout_processor(conn, merchant)
    raw, invoice = invoice_for_message(conn, payment)
    if invoice.sent:
        conn.execute("UPDATE invoice_messages SET status='sent' WHERE payment=?", (payment["id"],))
        return
    if not valid_email(invoice.recipient):
        raise ReviewRequired("invoice_email_missing_or_ineligible")
    cfg = current_app.config
    if cfg["PAYLINK_MODE"] != "production" and invoice.recipient != cfg["EMAIL_TEST_TO"]:
        raise ReviewRequired("sandbox_email_recipient_required")
    if invoice_message_text(raw, payment) != raw.get("CustomerMemo", {}).get("value"):
        raise ReviewRequired("invoice_message_not_ready")
    claimed = conn.execute("UPDATE invoice_messages SET status='sending' WHERE payment=? AND status='ready'",
                           (payment["id"],))
    return payment if claimed.rowcount else None


def finish_invoice_send(job, payment):
    with db(write=True) as conn:
        merchant = merchant_lock(conn, job["merchant"])
        error = None
        try:
            if not merchant["invoice_message_opt_in"]:
                raise ReviewRequired("invoice_message_delivery_disabled")
            current = scoped(conn, "payment_requests", merchant["id"], payment["id"])
            if not current or current["status"] != "open":
                raise ReviewRequired("invoice_message_ineligible")
            raw, invoice = invoice_for_message(conn, payment)
            if invoice_message_text(raw, payment) != raw.get("CustomerMemo", {}).get("value"):
                raise ReviewRequired("invoice_message_not_ready")
            if not invoice.sent:
                cfg = current_app.config
                if not valid_email(invoice.recipient) or (
                    cfg["PAYLINK_MODE"] != "production" and invoice.recipient != cfg["EMAIL_TEST_TO"]
                ):
                    raise ReviewRequired("invoice_email_missing_or_ineligible")
                result = accounting_call(conn, payment, "send_invoice", invoice.id, invoice.recipient)
                if (str(result.get("Id")) != invoice.id or result.get("EmailStatus") != "EmailSent"
                        or result.get("CustomerMemo", {}).get("value") != raw["CustomerMemo"]["value"]):
                    raise ReviewRequired("invoice_send_unverified")
        except ReviewRequired as exc:
            error = str(exc)
        except (ProviderError, PaymentError, KeyError, ValueError, TypeError):
            error = "invoice_delivery_outcome_unknown"
        conn.execute("UPDATE invoice_messages SET status=? WHERE payment=?",
                     ("review" if error else "sent", payment["id"]))
        audit(conn, merchant["id"], error or "quickbooks_invoice_sent", payment["id"])
        update_job(conn, job, "review" if error else "done", error)


def email_job(conn, merchant, job):
    payment = scoped(conn, "payment_requests", merchant["id"], job["subject"])
    if not payment or not merchant["email_opt_in"] or merchant["invoice_message_opt_in"] or payment["status"] != "open":
        return
    processor(conn, merchant["id"], initiating=True)
    invoice = read_invoice(conn, payment)
    if not invoice or not invoice.sent or not valid_email(invoice.recipient) or invoice.cents <= 0:
        raise ReviewRequired("invoice_email_missing_or_ineligible")
    if invoice.customer != payment["customer_id"] or invoice.currency != payment["currency"]:
        raise ReviewRequired("invoice_identity_changed")
    cfg = current_app.config
    if not cfg["SMTP_HOST"] or not valid_email(cfg["EMAIL_FROM"]):
        raise PaymentError("email_configuration_required")
    recipient = invoice.recipient if cfg["PAYLINK_MODE"] == "production" else cfg["EMAIL_TEST_TO"]
    if not valid_email(recipient):
        raise PaymentError("sandbox_email_recipient_required")
    conn.execute("INSERT INTO email_deliveries VALUES (?,'sending')", (payment["id"],))
    msg = EmailMessage()
    msg["To"] = recipient
    msg["From"] = cfg["EMAIL_FROM"]
    msg["Subject"] = "Payment link for your invoice"
    msg.set_content(f"{merchant['name']} sent {invoice.description} through QuickBooks. "
                    f"View the current balance and pay securely at:\n\n"
                    f"{payment_url(payment['public_key'])}\n")
    return msg


def send_email(msg):
    cfg = current_app.config
    with smtplib.SMTP_SSL(cfg["SMTP_HOST"], int(cfg["SMTP_PORT"] or 465), timeout=10,
                          context=ssl.create_default_context()) as smtp:
        if cfg["SMTP_USER"]:
            smtp.login(cfg["SMTP_USER"], cfg["SMTP_PASSWORD"])
        smtp.send_message(msg)


def verify_accounting(conn, payment, tx, accounting_id):
    record = accounting_call(conn, payment, "payment", accounting_id)
    if (str(record.get("Id")) != accounting_id or
            str(record.get("CustomerRef", {}).get("value")) != payment["customer_id"] or
            record.get("CurrencyRef", {}).get("value", "USD") != tx["currency"] or
            minor(record.get("TotalAmt")) != tx["cents"]):
        raise ReviewRequired("quickbooks_payment_mismatch")
    linked = sum(minor(line["Amount"]) for line in record.get("Line", [])
                 if any(str(link.get("TxnId")) == payment["invoice_id"] and link.get("TxnType") == "Invoice"
                        for link in line.get("LinkedTxn", [])))
    if linked != tx["cents"]:
        raise ReviewRequired("quickbooks_invoice_link_mismatch")
    audit(conn, tx["merchant"], "accounting_verified", tx["id"])


def accounting(conn, merchant, job):
    tx = scoped(conn, "transactions", merchant["id"], job["subject"])
    if not tx or tx["status"] != "paid" or tx["method"] == "demo" or tx["accounting_id"]:
        return
    payment = scoped(conn, "payment_requests", merchant["id"], tx["payment"])
    # Persist intent before posting. Every attempt uses exactly the same provider request ID and payload.
    if not tx["accounting_plan"]:
        invoice = read_invoice(conn, payment)
        if (not invoice or invoice.customer != payment["customer_id"] or
                invoice.currency != tx["currency"] or invoice.cents < tx["cents"]):
            raise ReviewRequired("invoice_balance_or_identity_conflict")
        conn.execute("UPDATE transactions SET accounting_plan=? WHERE id=?", (str(now()), tx["id"]))
        enqueue(conn, tx["merchant"], "accounting_post", tx["id"], "accounting-post:" + tx["id"])


def accounting_post(conn, merchant, job):
    tx = scoped(conn, "transactions", merchant["id"], job["subject"])
    if not tx or tx["status"] != "paid" or not tx["accounting_plan"] or tx["accounting_id"]:
        return
    payment = scoped(conn, "payment_requests", merchant["id"], tx["payment"])
    if now() - int(tx["accounting_plan"]) > 86400:
        raise ReviewRequired("accounting_retry_window_exceeded")
    reference = "PL" + tx["id"].replace("-", "")[:16]
    external = accounting_call(conn, payment, "find_payment", payment["invoice_id"], reference)
    if not external:
        invoice = read_invoice(conn, payment)
        if (not invoice or invoice.customer != payment["customer_id"] or
                invoice.currency != tx["currency"] or invoice.cents < tx["cents"]):
            raise ReviewRequired("invoice_balance_or_identity_conflict")
        external = accounting_call(conn, payment, "record_payment", payment["invoice_id"],
                                   payment["customer_id"], tx["cents"], tx["currency"], reference, tx["id"])
    conn.execute("UPDATE transactions SET accounting_id=? WHERE id=?", (external, tx["id"]))
    enqueue(conn, tx["merchant"], "accounting_verify", tx["id"], "accounting-verify:" + tx["id"])


def accounting_verify(conn, merchant, job):
    tx = scoped(conn, "transactions", merchant["id"], job["subject"])
    payment = scoped(conn, "payment_requests", merchant["id"], tx["payment"])
    verify_accounting(conn, payment, tx, tx["accounting_id"])


def onboarding(conn, merchant, job):
    local = conn.execute("SELECT * FROM processors WHERE merchant=?", (merchant["id"],)).fetchone()
    if not local or not local["form_id"] or local["status"] == "DISCONNECTED":
        return
    client = Finix()
    state, remote = client.onboarding_state(local["form_id"])
    if remote:
        if local["provider_merchant"] and local["provider_merchant"] != remote["id"]:
            raise ReviewRequired("finix_merchant_identity_changed")
        linked = conn.execute("SELECT merchant FROM processors WHERE provider_merchant=? OR identity_id=?",
                              (remote["id"], remote["identity"])).fetchone()
        if linked and linked["merchant"] != merchant["id"]:
            raise ReviewRequired("finix_identity_already_linked")
        conn.execute("UPDATE processors SET provider_merchant=?,identity_id=?,profile_id=?,verified_name=? "
                     "WHERE merchant=?", (remote["id"], remote["identity"], remote["merchant_profile"],
                                          remote["merchant_name"], merchant["id"]))
    conn.execute("UPDATE processors SET status=?,refresh_after=? WHERE merchant=?",
                 (state, now() + 300, merchant["id"]))
    if state != local["status"]:
        audit(conn, merchant["id"], "finix_" + state.lower(), local["form_id"])
    if state == "APPROVED":
        apply_price(conn, merchant["id"], client)


def reconcile_checkout(conn, merchant, job):
    checkout = scoped(conn, "checkout_sessions", merchant["id"], job["subject"])
    if not checkout or checkout["status"] == "expired":
        return
    client, local = processor(conn, merchant["id"])
    attempts = client.attempts(checkout["provider_link"])
    pending = False
    seen = set()
    for attempt in attempts:
        if attempt.get("merchant_id") != local["provider_merchant"]:
            raise ReviewRequired("finix_attempt_merchant_mismatch")
        if provider_id := attempt.get("transfer_id"):
            raw = client.transaction(provider_id)
            tx_id = verify_payment(conn, merchant["id"], checkout, raw, client, local["provider_merchant"])
            if tx_id:
                seen.add(tx_id)
        elif attempt.get("state") in {"PENDING", "UNKNOWN", "SUCCEEDED"}:
            pending = True
    if len(seen) > 1:
        raise ReviewRequired("multiple_finix_payments")
    if seen:
        return
    if checkout["expires"] + 300 <= now():
        remote = client.payment_link(checkout["provider_link"])
        if (remote.get("id") != checkout["provider_link"] or
                remote.get("merchant_id") != local["provider_merchant"] or
                remote.get("application_id") != client.application or pending or
                remote.get("state") not in {"EXPIRED", "DEACTIVATED"}):
            conn.execute("UPDATE checkout_sessions SET status='review',token=NULL WHERE id=?", (checkout["id"],))
            raise ReviewRequired("finix_checkout_outcome_unconfirmed")
        conn.execute("UPDATE checkout_sessions SET status='expired',token=NULL WHERE id=?", (checkout["id"],))
        audit(conn, merchant["id"], "checkout_expired", checkout["id"])
        return
    delay = 90
    enqueue(conn, merchant["id"], "checkout_reconcile", checkout["id"],
            f"checkout:{checkout['id']}:{now() + delay}", delay)


def transfer(conn, merchant, job):
    tx = scoped(conn, "transactions", merchant["id"], job["subject"])
    if not tx or tx["status"] not in {"paid", "pending"}:
        return
    checkout = scoped(conn, "checkout_sessions", merchant["id"], tx["checkout"])
    client, local = processor(conn, merchant["id"])
    raw = client.transaction(tx["provider_id"])
    verify_payment(conn, merchant["id"], checkout, raw, client, local["provider_merchant"])
    if raw["state"] in {"FAILED", "CANCELED", "RETURNED"}:
        return
    age = now() - tx["created"]
    if age < 65 * 86400 and (tx["method"] == "ach" or raw["state"] != "SUCCEEDED"):
        delay = 1800 if age < 7 * 86400 else 86400
        enqueue(conn, merchant["id"], "transfer", tx["id"], f"transfer:{tx['id']}:{now() + delay}", delay)
    elif raw["state"] in {"PENDING", "UNKNOWN"}:
        raise ReviewRequired("finix_transfer_still_pending")


def ach_return(conn, merchant, job):
    tx = scoped(conn, "transactions", merchant["id"], job["subject"])
    if not tx or tx["method"] != "ach" or tx["status"] == "returned":
        return
    client, local = processor(conn, merchant["id"])
    raw = client.transaction(job["data"])
    if raw.get("state") in {"PENDING", "UNKNOWN"}:
        raise ProviderError("finix_ach_return", 425)
    if (raw.get("merchant") != local["provider_merchant"] or raw.get("parent_transfer") != tx["provider_id"] or
            raw.get("type") != "REVERSAL" or raw.get("subtype") != "SYSTEM" or
            raw.get("currency") != tx["currency"] or raw.get("amount") != tx["cents"] or
            raw.get("state") != "SUCCEEDED"):
        raise ReviewRequired("finix_ach_return_needs_review")
    payment = scoped(conn, "payment_requests", merchant["id"], tx["payment"])
    set_transaction_state(conn, payment, tx["id"], "returned", "ach")


def fees(conn, merchant, job):
    tx = scoped(conn, "transactions", merchant["id"], job["subject"])
    client, local = processor(conn, merchant["id"])
    rows = client.fees(tx["provider_id"])
    if not rows and job["attempts"] < 6:
        raise ProviderError("finix_fees", 425)
    for row in rows:
        if (row.get("linked_to") != tx["provider_id"] or row.get("merchant") != local["provider_merchant"] or
                row.get("currency") != tx["currency"] or type(row.get("amount")) is not int):
            raise ReviewRequired("finix_fee_mismatch")
        conn.execute("INSERT INTO transaction_fees VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
                     (row["id"], merchant["id"], tx["id"], row["amount"], row["currency"],
                      row.get("category"), row.get("fee_type"), row.get("fee_profile")))
        if row.get("fee_profile"):
            price = conn.execute("SELECT fee_profile FROM pricing WHERE merchant=? AND id=?",
                                 (merchant["id"], tx["pricing_id"])).fetchone()
            if price and row["fee_profile"] != price["fee_profile"]:
                raise ReviewRequired("finix_fee_profile_drift")


def refund(conn, merchant, job):
    row = scoped(conn, "refunds", merchant["id"], job["subject"])
    if not row or row["status"] not in {"requested", "pending"}:
        return
    tx = scoped(conn, "transactions", merchant["id"], row["tx"])
    client, local = processor(conn, merchant["id"], initiating=True)
    if row["provider_id"]:
        result = client.transaction(row["provider_id"])
    else:
        if job["attempts"]:
            matches = [result for result in client.reversals(tx["provider_id"])
                       if result.get("idempotency_id") == row["id"]]
            if len(matches) != 1:
                raise ReviewRequired("refund_outcome_unknown")
            result = matches[0]
        else:
            # The first processor write is dispatched only after its intent commits.
            return client, local["provider_merchant"], row, tx
    complete_refund(conn, merchant["id"], row, tx, result, local["provider_merchant"])


def complete_refund(conn, merchant, row, tx, result, remote):
    if (result.get("merchant") != remote or result.get("type") != "REVERSAL" or
            result.get("currency") != tx["currency"] or result.get("amount") != row["cents"] or
            (result.get("parent_transfer") != tx["provider_id"] and
             result.get("_links", {}).get("parent", {}).get("href", "").rsplit("/", 1)[-1] != tx["provider_id"])):
        raise ReviewRequired("finix_refund_mismatch")
    identifier = Finix.identifier(result["id"])
    state = {"SUCCEEDED": "completed", "PENDING": "pending", "UNKNOWN": "pending",
             "FAILED": "failed", "CANCELED": "failed", "RETURNED": "review"}.get(result.get("state"))
    if not state:
        raise ReviewRequired("unrecognized_refund_status")
    conn.execute("UPDATE refunds SET status=?,provider_id=? WHERE id=?", (state, identifier, row["id"]))
    if state == "pending":
        if now() - row["requested"] > 30 * 86400:
            raise ReviewRequired("refund_still_pending")
        enqueue(conn, merchant, "refund", row["id"], f"refund:{row['id']}:{now() + 300}", 300)
    elif state == "completed":
        payment = scoped(conn, "payment_requests", merchant, tx["payment"])
        audit(conn, merchant, "refund_accounting_review", row["id"])
        event(conn, payment, "payment.refunded", row["id"])


def outbound(conn, merchant, job):
    target = conn.execute("SELECT * FROM webhook_destinations WHERE merchant=?", (merchant["id"],)).fetchone()
    if not target:
        return
    host = urlsplit(target["url"]).hostname
    allowed = (current_app.config["OUTBOUND_WEBHOOK_HOSTS"] or "").lower().split(",")
    if host not in {item.strip() for item in allowed}:
        raise ReviewRequired("webhook_host_disallowed")
    data = simplejson.loads(job["data"]) | {"id": job["job_key"], "merchant": merchant["id"]}
    raw = dump(data).encode()
    timestamp = str(now())
    signed = signature(decrypt(target["secret"]).encode(), timestamp.encode() + b"." + raw)
    call("outbound", "POST", target["url"], data=raw, headers={
        "Content-Type": "application/json", "Paylink-Signature": "v1=" + signed,
        "Paylink-Timestamp": timestamp, "Paylink-Event-Id": job["job_key"],
    })


HANDLERS = {
    "poll": poll, "invoice": apply_invoice, "email": email_job, "accounting": accounting,
    "accounting_post": accounting_post, "accounting_verify": accounting_verify, "onboarding": onboarding,
    "checkout_reconcile": reconcile_checkout, "transfer": transfer, "refund": refund, "ach_return": ach_return,
    "fees": fees, "outbound": outbound, "invoice_message": publish_invoice_message,
    "invoice_send": prepare_invoice_send,
}


def update_job(conn, job, status, error=None, delay=0):
    conn.execute("UPDATE jobs SET status=?,error=?,attempts=attempts+1,due=? WHERE job_key=?",
                 (status, error, now() + delay, job["job_key"]))


def finish_dispatch(job, prepared):
    result = None
    error = None
    try:
        if job["kind"] == "email":
            send_email(prepared)
        else:
            client, _, row, tx = prepared
            result = client.refund(tx["provider_id"], row["cents"], row["id"])
    except (ProviderError, ReviewRequired, ValueError, smtplib.SMTPException, OSError):
        error = "delivery_outcome_unknown" if job["kind"] == "email" else "refund_outcome_unknown"
    with db(write=True) as conn:
        merchant_lock(conn, job["merchant"])
        if job["kind"] == "email":
            conn.execute("UPDATE email_deliveries SET status=? WHERE payment=?",
                         ("review" if error else "sent", job["subject"]))
        else:
            _, remote, row, tx = prepared
            if error:
                enqueue(conn, job["merchant"], "refund", row["id"], "refund-verify:" + row["id"], 60)
                conn.execute("UPDATE jobs SET attempts=1 WHERE job_key=?", ("refund-verify:" + row["id"],))
            else:
                try:
                    complete_refund(conn, job["merchant"], row, tx, result, remote)
                except (ReviewRequired, KeyError, ValueError, TypeError):
                    error = "finix_refund_response_unverified"
                    conn.execute("UPDATE refunds SET status='review' WHERE id=?", (row["id"],))
        update_job(conn, job, "review" if error else "done", error)


def run_one():
    prepared = None
    with db(write=True) as conn:
        lock = " FOR UPDATE SKIP LOCKED" if conn.postgres else ""
        job = conn.execute("SELECT * FROM jobs WHERE status='ready' AND due<=? "
                           "ORDER BY due,job_key LIMIT 1" + lock, (now(),)).fetchone()
        if not job:
            return False
        merchant = merchant_lock(conn, job["merchant"])
        try:
            prepared = HANDLERS[job["kind"]](conn, merchant, job)
        except ReviewRequired as exc:
            update_job(conn, job, "review", str(exc))
            audit(conn, job["merchant"], str(exc), job["subject"])
        except (ProviderError, PaymentError) as exc:
            error = exc.code if isinstance(exc, PaymentError) else str(exc)
            if job["attempts"] >= 8:
                update_job(conn, job, "review", error)
            else:
                update_job(conn, job, "ready", error, min(3600, 30 * 2 ** job["attempts"]))
        except (KeyError, TypeError, ValueError):
            update_job(conn, job, "review", "unexpected_provider_data")
            audit(conn, job["merchant"], "unexpected_provider_data", job["subject"])
        else:
            update_job(conn, job, "dispatching" if prepared else "done")
    if prepared:
        if job["kind"] == "invoice_send":
            finish_invoice_send(job, prepared)
        else:
            finish_dispatch(job, prepared)
    return True


def schedule():
    with db(write=True) as conn:
        rows = conn.execute("SELECT merchant FROM connections WHERE adapter='quickbooks' "
                            "AND status='connected' AND scout_after<=?", (now(),)).fetchall()
        for row in rows:
            merchant = row["merchant"]
            enqueue(conn, merchant, "poll", "1", f"poll:{merchant}:{now() // 300}", data="1")
        for row in conn.execute("SELECT merchant FROM processors WHERE form_id IS NOT NULL "
                                "AND status<>'DISCONNECTED' AND refresh_after<=?", (now(),)).fetchall():
            merchant = row["merchant"]
            enqueue(conn, merchant, "onboarding", merchant, f"onboarding:{merchant}:{now() // 300}")
        for row in conn.execute("SELECT merchant,subject FROM jobs WHERE status='dispatching' "
                                "AND kind='refund' AND due<?", (now() - 60,)).fetchall():
            key = "refund-verify:" + row["subject"]
            enqueue(conn, row["merchant"], "refund", row["subject"], key)
            conn.execute("UPDATE jobs SET attempts=1 WHERE job_key=? AND attempts=0", (key,))
        conn.execute("DELETE FROM rate_limits WHERE window_start<?", (now() // 60 - 1440,))


def worker(once=False):
    while True:
        try:
            schedule()
            for _ in range(100):
                if not run_one():
                    break
        except Exception as exc:
            if once:
                raise
            logging.error("Background processing interrupted (%s)", type(exc).__name__)
        if once:
            return
        time.sleep(10)
