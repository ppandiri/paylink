"""Magnus web application and operator entry points."""
import hmac
import re
import secrets
import uuid
from functools import wraps
from urllib.parse import urlsplit

import click
from flask import (
    Blueprint, Flask, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for,
)
from werkzeug.exceptions import HTTPException, TooManyRequests
from werkzeug.security import check_password_hash, generate_password_hash

import jobs
from config import configure
from integrations import ProviderError, QuickBooks, ReviewRequired, major, minor
from payments import PaymentError, accounting_call, active_checkout, create_request, initialize_checkout, merchant_lock
from processors import Finix
from revenue import ASSUMPTIONS, STRATEGIES, effective, latest, monthly
from security import decrypt, digest, dump, encrypt, finix_signature, keyed, new_key, signature, valid_email
from storage import audit, check_environment, db, enqueue, migrate, now


def create_app(overrides=None):
    app = Flask(__name__)
    configure(app, overrides)
    app.register_blueprint(web)
    app.register_blueprint(api)
    app.jinja_env.globals["csrf"] = csrf
    app.jinja_env.globals["money"] = money
    app.context_processor(lambda: {"mode": app.config["PAYLINK_MODE"], "support": app.config["SUPPORT_EMAIL"]})
    app.before_request(security_checks)
    app.after_request(headers)
    for error in (HTTPException, PaymentError, ProviderError, ReviewRequired):
        app.register_error_handler(error, error_response)
    app.add_url_rule("/healthz", "health", health)
    # Resolve shared public endpoints consistently from Jinja and Flask.
    for endpoint in ("home", "setup", "developers", "policy"):
        app.add_url_rule({"home": "/", "setup": "/setup", "developers": "/developers",
                          "policy": "/<any(privacy,terms):page>"}[endpoint],
                         endpoint, app.view_functions["web." + endpoint], build_only=True)
    app.cli.add_command(migrate_command)
    app.cli.add_command(worker_command)
    app.cli.add_command(issue_key)
    app.cli.add_command(revoke_key)
    app.cli.add_command(webhook_target)
    app.cli.add_command(import_statement)
    app.cli.add_command(set_ach)
    if app.config["PAYLINK_MODE"] == "demo" and not app.config["DATABASE_URL"]:
        with app.app_context():
            migrate()
    return app


def money(cents):
    return f"${major(cents):,.2f}" if cents is not None else "—"


def csrf():
    if "csrf" not in session:
        session["csrf"] = new_key()
    return session["csrf"]


def secure_compare(left, right):
    return hmac.compare_digest(left.encode(), right.encode())


def rate(conn, bucket, limit):
    conn.execute("INSERT INTO rate_limits VALUES (?,?,1) ON CONFLICT(bucket,window_start) "
                 "DO UPDATE SET hits=rate_limits.hits+1", (keyed(bucket), now() // 60))
    return conn.execute("SELECT hits FROM rate_limits WHERE bucket=? AND window_start=?",
                        (keyed(bucket), now() // 60)).fetchone()["hits"] <= limit


def security_checks():
    cfg = current_app.config
    if request.endpoint == "health":
        return
    if cfg["SESSION_COOKIE_SECURE"] and not request.is_secure:
        proxy_https = cfg["TRUST_HOSTING_PROXY"] and request.headers.get("X-Forwarded-Proto") == "https"
        if not proxy_https:
            if request.method in {"GET", "HEAD"}:
                return redirect(cfg["PUBLIC_BASE_URL"] + request.path, code=308)
            abort(400)
    if request.endpoint == "static":
        return
    if cfg["DATABASE_URL"]:
        with db() as conn:
            check_environment(conn)
    if request.method == "POST" and request.blueprint == "web" and not request.path.startswith("/hooks/"):
        sent = request.form.get("csrf", "")
        if not session.get("csrf") or not secure_compare(sent, session["csrf"]):
            abort(400)


def headers(response):
    response.headers.update({
        "Content-Security-Policy": "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    })
    if current_app.config["SESSION_COOKIE_SECURE"]:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.path.startswith(("/p/", "/pay/", "/api/", "/ops", "/setup", "/auth/", "/hooks/")):
        response.headers["Cache-Control"] = "no-store"
    return response


def error_response(exc):
    if isinstance(exc, PaymentError):
        code, status = exc.code, exc.status
    elif isinstance(exc, HTTPException):
        code, status = exc.name.lower().replace(" ", "_"), exc.code
    elif isinstance(exc, ReviewRequired):
        code, status = "requires_review", 409
    else:
        code, status = "provider_unavailable", 503
    if request.path.startswith(("/api/", "/hooks/")):
        return jsonify(error={"code": code}), status
    return render_template("error.html", code=code, status=status), status


def health():
    try:
        with db() as conn:
            check_environment(conn)
    except Exception:
        return jsonify(status="unavailable"), 503
    return jsonify(status="ok")


web = Blueprint("web", __name__)
api = Blueprint("api", __name__, url_prefix="/api/v1")


@web.get("/")
def home():
    return render_template("home.html")


@web.get("/developers")
def developers():
    return render_template("developers.html")


@web.get("/<any(privacy,terms):page>")
def policy(page):
    return render_template("policy.html", page=page)


def merchant_only(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("merchant"):
            return redirect(url_for("web.signin"))
        return view(*args, **kwargs)
    return wrapped


@web.route("/setup/register", methods=["GET", "POST"])
def register():
    if request.method == "GET":
        return render_template("account.html", registering=True)
    form = request.form
    email = form.get("email", "").strip().lower()
    name = form.get("name", "").strip()
    password = form.get("password", "")
    with db(write=True) as conn:
        allowed = rate(conn, "register:" + (request.remote_addr or ""), 8)
        if not allowed:
            return error_response(PaymentError("too_many_requests", 429))
        if not valid_email(email) or not 2 <= len(name) <= 120 or not 12 <= len(password) <= 128:
            return render_template("account.html", registering=True, error="Check your business name, email and password."), 400
        merchant = str(uuid.uuid4())
        result = conn.execute(
            "INSERT INTO merchants(id,name,email,password_hash,created) VALUES (?,?,?,?,?) ON CONFLICT(email) DO NOTHING",
            (merchant, name, email, generate_password_hash(password), now()),
        )
        if not result.rowcount:
            return render_template("account.html", registering=True,
                                   error="Unable to register. If you have an account, sign in."), 409
        audit(conn, merchant, "merchant_registered", merchant)
    session.clear()
    session.permanent = True
    session["merchant"] = merchant
    return redirect(url_for("setup"))


@web.route("/setup/sign-in", methods=["GET", "POST"])
@web.route("/login", methods=["GET", "POST"])
def signin():
    if request.method == "GET":
        return render_template("account.html")
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    with db(write=True) as conn:
        ip_ok = rate(conn, "login:ip:" + (request.remote_addr or ""), 14)
        email_ok = rate(conn, "login:email:" + email[:254], 8)
        row = conn.execute("SELECT * FROM merchants WHERE email=?", (email,)).fetchone()
    if not ip_ok or not email_ok:
        abort(429)
    if not row or len(password) > 128 or not check_password_hash(row["password_hash"], password):
        return render_template("account.html", error="The email or password was incorrect."), 401
    session.clear()
    session.permanent = True
    session["merchant"] = row["id"]
    return redirect(url_for("setup"))


@web.post("/setup/sign-out")
def signout():
    session.clear()
    return redirect(url_for("home"))


@web.get("/setup")
def setup():
    if not (merchant := session.get("merchant")):
        return render_template("start.html")
    with db() as conn:
        seller = conn.execute("SELECT * FROM merchants WHERE id=?", (merchant,)).fetchone()
        if not seller:
            session.clear()
            return redirect(url_for("setup"))
        price = latest(conn, merchant)
        current = effective(conn, merchant)
        processor = conn.execute("SELECT * FROM processors WHERE merchant=?", (merchant,)).fetchone()
        qbo = conn.execute("SELECT status FROM connections WHERE merchant=? AND adapter='quickbooks'",
                           (merchant,)).fetchone()
        portal = conn.execute("SELECT public_key FROM invoice_portals WHERE merchant=? AND enabled=1",
                              (merchant,)).fetchone()
        invoice_messages = []
        if seller["invoice_message_opt_in"] and qbo and qbo["status"] == "connected":
            invoice_messages = conn.execute(
                "SELECT p.id,p.description,p.cents,m.status,j.status AS job_status,j.error "
                "FROM payment_requests p JOIN invoice_messages m ON m.payment=p.id "
                "LEFT JOIN jobs j ON j.job_key='invoice-send:' || p.id "
                "WHERE p.merchant=? AND p.status='open' AND m.status<>'sent' "
                "ORDER BY p.created DESC LIMIT 25", (merchant,),
            ).fetchall()
    return render_template("setup.html", seller=seller, price=price, effective=current, processor=processor, qbo=qbo,
                           finix_configured=bool(current_app.config["FINIX_APPLICATION_ID"]), invoice_messages=invoice_messages,
                           sandbox_test=current_app.config["FINIX_SANDBOX_TEST_MERCHANT"] == merchant,
                           portal_url=(current_app.config["PUBLIC_BASE_URL"] + url_for("web.find_invoice",
                                       public_key=portal["public_key"])) if portal else None,
                           qbo_configured=qbo_configured())


@web.get("/setup/pricing/<price_id>")
@merchant_only
def pricing_terms(price_id):
    with db() as conn:
        price = conn.execute("SELECT * FROM pricing WHERE merchant=? AND id=?",
                             (session["merchant"], price_id)).fetchone()
        if not price:
            abort(404)
    return render_template("pricing_terms.html", price=price)


@web.post("/setup/accept")
@merchant_only
def accept():
    merchant = session["merchant"]
    with db(write=True) as conn:
        merchant_lock(conn, merchant)
        price = latest(conn, merchant)
        if not price or price["id"] != request.form.get("price") or request.form.get("consent") != "yes":
            raise PaymentError("pricing_acceptance_required")
        if not price["accepted"]:
            conn.execute("UPDATE pricing SET accepted=? WHERE id=?", (now(), price["id"]))
            audit(conn, merchant, "pricing_accepted", price["id"])
            enqueue(conn, merchant, "onboarding", merchant, "accepted:" + price["id"])
    return redirect(url_for("setup"))


@web.post("/setup/finix")
@merchant_only
def onboard():
    merchant = session["merchant"]
    cfg = current_app.config
    if cfg["PAYLINK_MODE"] == "production" and not cfg["LIVE_PAYMENTS_ENABLED"]:
        raise PaymentError("production_onboarding_disabled", 503)
    with db(write=True) as conn:
        seller = merchant_lock(conn, merchant)
        price = latest(conn, merchant)
        if not price or not price["accepted"]:
            raise PaymentError("pricing_acceptance_required")
        row = conn.execute("SELECT * FROM processors WHERE merchant=?", (merchant,)).fetchone()
        if row and row["status"] in {"APPROVED", "PROCESSING_DISABLED", "DISCONNECTED", "REJECTED"}:
            raise PaymentError("merchant_onboarding_already_on_file")
        form = row["form_id"] if row else None
        client = Finix()
        form_id, link = client.onboard(seller, price["terms_url"], form, price["id"])
        conn.execute("INSERT INTO processors(merchant,form_id,status) VALUES (?,?,'IN_PROGRESS') "
                     "ON CONFLICT(merchant) DO UPDATE SET refresh_after=0", (merchant, form_id))
        audit(conn, merchant, "finix_onboarding_link_issued", form_id)
    return redirect(link, code=303)


@web.post("/setup/refresh")
@merchant_only
def refresh_status():
    merchant = session["merchant"]
    with db(write=True) as conn:
        merchant_lock(conn, merchant)
        enqueue(conn, merchant, "onboarding", merchant, f"refresh:{merchant}:{now() // 30}")
    flash("Status check queued. Refresh this page in a moment.")
    return redirect(url_for("setup"))


@web.post("/setup/preferences")
@merchant_only
def preferences():
    merchant = session["merchant"]
    method = request.form.get("invoice_delivery")
    on_invoice = method == "on_invoice"
    separate_email = method == "separate_email" or (method is None and request.form.get("email_opt_in") == "yes")
    with db(write=True) as conn:
        seller = merchant_lock(conn, merchant)
        if on_invoice and not seller["invoice_message_opt_in"]:
            enqueue(conn, merchant, "poll", "1", f"invoice-message-poll:{merchant}:{now() // 30}", data="1")
        if method == "default_message":
            conn.execute("INSERT INTO invoice_portals(merchant,public_key) VALUES (?,?) "
                         "ON CONFLICT(merchant) DO UPDATE SET enabled=1", (merchant, new_key()))
        else:
            conn.execute("UPDATE invoice_portals SET enabled=0 WHERE merchant=?", (merchant,))
        conn.execute("UPDATE merchants SET email_opt_in=?,invoice_message_opt_in=? WHERE id=?",
                     (int(separate_email), int(on_invoice), merchant))
        audit(conn, merchant, "delivery_preference_updated", merchant)
    flash("Your preferences were saved.")
    return redirect(url_for("setup"))


@web.post("/setup/invoices/check")
@merchant_only
def check_invoices():
    merchant = session["merchant"]
    with db(write=True) as conn:
        if not merchant_lock(conn, merchant)["invoice_message_opt_in"]:
            abort(409)
        enqueue(conn, merchant, "poll", "1", f"invoice-message-poll:{merchant}:{now() // 30}", data="1")
    flash("Invoice check queued.")
    return redirect(url_for("setup"))


@web.post("/setup/invoices/<payment_id>/send")
@merchant_only
def send_prepared_invoice(payment_id):
    merchant = session["merchant"]
    with db(write=True) as conn:
        if not merchant_lock(conn, merchant)["invoice_message_opt_in"]:
            abort(409)
        row = conn.execute(
            "SELECT m.status FROM invoice_messages m JOIN payment_requests p ON p.id=m.payment "
            "WHERE p.merchant=? AND p.id=? AND p.status='open'", (merchant, payment_id),
        ).fetchone()
        if not row:
            abort(404)
        if row["status"] != "ready":
            abort(409)
        key = "invoice-send:" + payment_id
        enqueue(conn, merchant, "invoice_send", payment_id, key)
        conn.execute("UPDATE jobs SET status='ready',error=NULL,attempts=0,due=? WHERE job_key=? AND status='review'",
                     (now(), key))
    flash("QuickBooks invoice delivery queued.")
    return redirect(url_for("setup"))


def qbo_configured():
    cfg = current_app.config
    return all(cfg[key] for key in ("QBO_CLIENT_ID", "QBO_CLIENT_SECRET", "QBO_REDIRECT_URI"))


@web.post("/auth/quickbooks")
@merchant_only
def qbo_start():
    if not qbo_configured() or current_app.config["PAYLINK_MODE"] == "demo":
        raise PaymentError("quickbooks_unavailable", 503)
    state = new_key()
    session["qbo_state"] = [digest(state), now()]
    return redirect(QuickBooks.authorize(state), code=303)


def record_event(conn, source, account, event):
    result = conn.execute("INSERT INTO events VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
                          (source, account, event, now()))
    return bool(result.rowcount)


@web.get("/auth/quickbooks/callback")
@merchant_only
def qbo_callback():
    state = session.pop("qbo_state", None)
    candidate = request.args.get("state", "")
    if not state or not secure_compare(digest(candidate), state[0]) or now() - state[1] > 600:
        abort(400)
    merchant = session["merchant"]
    with db(write=True) as conn:
        if not record_event(conn, "oauth", merchant, state[0]):
            abort(400)
    realm = request.args.get("realmId", "")
    code = request.args.get("code", "")
    if not re.fullmatch(r"[0-9]{1,32}", realm) or not 1 <= len(code) <= 2048:
        raise PaymentError("quickbooks_authorization_incomplete", 400)
    realm_key = keyed("realm:" + realm)
    with db(write=True) as conn:
        merchant_lock(conn, merchant)
        own = conn.execute("SELECT external_key FROM connections WHERE merchant=? AND adapter='quickbooks'",
                           (merchant,)).fetchone()
        other = conn.execute("SELECT merchant FROM connections WHERE adapter='quickbooks' AND external_key=?",
                             (realm_key,)).fetchone()
        if (own and own["external_key"] != realm_key) or (other and other["merchant"] != merchant):
            raise PaymentError("quickbooks_company_conflict")
        auth = QuickBooks.token(grant_type="authorization_code", code=code,
                                redirect_uri=current_app.config["QBO_REDIRECT_URI"]) | {"realm": realm}
        updated = conn.execute(
            "INSERT INTO connections(merchant,adapter,external_key,credentials,status,generation) "
            "VALUES (?,'quickbooks',?,?,'connected',?) ON CONFLICT DO NOTHING",
            (merchant, realm_key, encrypt(auth), new_key()),
        )
        if not updated.rowcount and not own:
            raise PaymentError("quickbooks_company_conflict")
        if own:
            conn.execute("UPDATE connections SET credentials=?,status='connected',scout_after=0,generation=? "
                         "WHERE merchant=? AND adapter='quickbooks'",
                         (encrypt(auth), new_key(), merchant))
        audit(conn, merchant, "quickbooks_connected", merchant)
    return redirect(url_for("setup"))


@web.post("/auth/quickbooks/disconnect")
@merchant_only
def qbo_disconnect():
    merchant = session["merchant"]
    with db(write=True) as conn:
        merchant_lock(conn, merchant)
        row = conn.execute("SELECT credentials FROM connections WHERE merchant=? AND adapter='quickbooks'",
                           (merchant,)).fetchone()
        if row and row["credentials"]:
            try:
                QuickBooks.revoke(decrypt(row["credentials"])["refresh"])
            except ProviderError as exc:
                if exc.status != 400:
                    raise
            conn.execute("UPDATE connections SET credentials=NULL,status='disconnected' "
                         "WHERE merchant=? AND adapter='quickbooks'", (merchant,))
            audit(conn, merchant, "quickbooks_disconnected", merchant)
    return redirect(url_for("setup"))


@web.route("/pay/<public_key>", methods=["GET", "POST"])
def find_invoice(public_key):
    with db(write=request.method == "POST") as conn:
        portal = conn.execute(
            "SELECT p.merchant,m.name FROM invoice_portals p JOIN merchants m ON m.id=p.merchant "
            "WHERE p.public_key=? AND p.enabled=1", (public_key,),
        ).fetchone()
        if not portal:
            abort(404)
        if request.method == "GET":
            return render_template("find_invoice.html", business=portal["name"])
        merchant = portal["merchant"]
        ip_ok = rate(conn, "invoice-lookup-ip:" + (request.remote_addr or ""), 10)
        portal_ok = rate(conn, "invoice-lookup-merchant:" + merchant, 30)
        if not ip_ok or not portal_ok:
            return error_response(TooManyRequests())
        merchant_lock(conn, merchant)
        enabled = conn.execute("SELECT enabled FROM invoice_portals WHERE merchant=?", (merchant,)).fetchone()
        if not enabled or not enabled["enabled"]:
            abort(404)
        connection = conn.execute("SELECT * FROM connections WHERE merchant=? AND adapter='quickbooks' "
                                  "AND status='connected'", (merchant,)).fetchone()
        number = request.form.get("invoice_number", "").strip()
        email = request.form.get("invoice_email", "").strip()
        amount = request.form.get("invoice_total", "").strip()
        invoice = None
        if connection and valid_email(email) and re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", amount):
            invoice = accounting_call(conn, connection, "find_sent_invoice", number, email, minor(amount))
        if invoice:
            payment = conn.execute("SELECT * FROM payment_requests WHERE merchant=? AND adapter=? "
                                   "AND external_key=? AND invoice_id=?",
                                   (merchant, connection["adapter"], connection["external_key"], invoice.id)).fetchone()
            if not payment:
                payment = create_request(conn, merchant, invoice.cents, invoice.currency, invoice.description,
                                         connection=connection, invoice=invoice)
            if (payment["status"] == "open" and payment["customer_id"] == invoice.customer
                    and payment["currency"] == invoice.currency):
                if payment["cents"] == invoice.cents or not active_checkout(conn, payment):
                    if payment["cents"] != invoice.cents:
                        conn.execute("UPDATE payment_requests SET cents=? WHERE id=?",
                                     (invoice.cents, payment["id"]))
                    return redirect(url_for("web.checkout", key=payment["public_key"]), code=303)
        return render_template("find_invoice.html", business=portal["name"], lookup_failed=True), 404


@web.get("/p/<key>")
@web.post("/p/<key>")
def checkout(key):
    with db(write=request.method == "POST") as conn:
        payment = conn.execute("SELECT * FROM payment_requests WHERE public_key=?", (key,)).fetchone()
        if not payment:
            legacy = conn.execute("SELECT * FROM links WHERE id=?", (key,)).fetchone()
            if not legacy or current_app.config["PAYLINK_MODE"] != "demo":
                abort(404)
            if request.method == "POST":
                conn.execute("UPDATE links SET status='paid',transaction_id=? WHERE id=? AND status='open'",
                             ("demo_" + new_key(), key))
                return redirect(url_for("web.checkout", key=key))
            return render_template("checkout.html", payment=legacy, seller="Magnus demonstration", legacy=True)
        merchant = payment["merchant"]
        seller = (merchant_lock(conn, merchant) if request.method == "POST" else
                  conn.execute("SELECT * FROM merchants WHERE id=?", (merchant,)).fetchone())
        remote = conn.execute("SELECT * FROM processors WHERE merchant=?", (merchant,)).fetchone()
        label = (remote["verified_name"] if remote else None) or seller["name"]
        if request.method == "POST":
            payment = conn.execute("SELECT * FROM payment_requests WHERE public_key=?", (key,)).fetchone()
            if not rate(conn, "checkout:" + key, 20):
                abort(429)
            try:
                hosted = initialize_checkout(conn, payment, seller)
            except (PaymentError, ProviderError, ReviewRequired) as exc:
                return error_response(exc)
            return redirect(hosted or url_for("web.checkout", key=key), code=303)
        if payment["status"] == "open" and payment["expires"] and payment["expires"] <= now():
            payment = dict(payment) | {"status": "expired"}
    returned = request.args.get("checking") == "1"
    return render_template("checkout.html", payment=payment, seller=label, checking=returned,
                           bank=bool(seller["allow_ach"] and payment["currency"] == "USD"))


@web.get("/p/<key>/return")
def checkout_return(key):
    with db(write=True) as conn:
        row = conn.execute("SELECT s.id,s.merchant FROM checkout_sessions s JOIN payment_requests p "
                           "ON p.id=s.payment WHERE p.public_key=? AND s.status IN ('active','review')", (key,)).fetchone()
        if row:
            enqueue(conn, row["merchant"], "checkout_reconcile", row["id"], f"return:{row['id']}:{now() // 15}")
    return redirect(url_for("web.checkout", key=key, checking=1))


@web.post("/hooks/quickbooks")
def qbo_webhook():
    verifier = current_app.config["QBO_WEBHOOK_VERIFIER"]
    raw = request.get_data()
    if not verifier or not secure_compare(signature(verifier.encode(), raw), request.headers.get("intuit-signature", "")):
        abort(401)
    events = request.get_json()
    if not isinstance(events, list):
        abort(400)
    with db(write=True) as conn:
        for entry in events:
            if not isinstance(entry, dict) or not str(entry.get("type", "")).startswith("qbo.invoice."):
                continue
            realm, invoice, event = (str(entry.get(key, "")) for key in ("intuitaccountid", "intuitentityid", "id"))
            if not all(re.fullmatch(r"[0-9]{1,32}", item) for item in (realm, invoice)) or not 1 <= len(event) <= 100:
                continue
            row = conn.execute("SELECT merchant FROM connections WHERE adapter='quickbooks' AND external_key=? "
                               "AND status='connected'", (keyed("realm:" + realm),)).fetchone()
            if row and record_event(conn, "quickbooks", row["merchant"], event):
                enqueue(conn, row["merchant"], "invoice", invoice, f"qbo:{row['merchant']}:{event}")
    return "", 204


@web.post("/hooks/finix")
def finix_webhook():
    raw = request.get_data()
    # Finix sends an empty probe before returning the signing key. Acknowledge
    # that probe without accepting or storing a webhook event.
    if raw.strip() in {b"", b"{}"}:
        return "", 204
    verifier = current_app.config["FINIX_WEBHOOK_SIGNING_KEY"]
    if not finix_signature(request.headers.get("Finix-Signature", ""), raw, verifier):
        abort(401)
    data = request.get_json()
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) or len(data["id"]) > 100:
        abort(400)
    event, embedded = data["id"], data.get("_embedded", {})
    if not isinstance(embedded, dict):
        abort(400)
    with db(write=True) as conn:
        if not record_event(conn, "finix", current_app.config["FINIX_APPLICATION_ID"] or "", event):
            return "", 204
        targets = []
        for item in embedded.get("transfer_attempts", []):
            row = conn.execute("SELECT id,merchant FROM checkout_sessions WHERE provider_link=?",
                               (item.get("entity_id"),)).fetchone()
            if row:
                targets.append(("checkout_reconcile", row["id"], row["merchant"]))
        for item in embedded.get("transfers", []):
            row = conn.execute("SELECT id,merchant FROM transactions WHERE provider_id=?",
                               (item.get("id"),)).fetchone()
            if row:
                targets.append(("transfer", row["id"], row["merchant"]))
            if item.get("type") == "REVERSAL" and item.get("subtype") == "SYSTEM" and item.get("id"):
                parent = conn.execute("SELECT id,merchant FROM transactions WHERE provider_id=? AND method='ach'",
                                      (item.get("parent_transfer"),)).fetchone()
                if parent:
                    enqueue(conn, parent["merchant"], "ach_return", parent["id"], "ach-return:" + event,
                            data=item["id"])
        for item in embedded.get("disputes", []):
            row = conn.execute("SELECT id,merchant FROM transactions WHERE provider_id=?",
                               (item.get("transfer"),)).fetchone()
            if row:
                audit(conn, row["merchant"], "finix_dispute_review", row["id"])
        for item in embedded.get("onboarding_forms", []):
            row = conn.execute("SELECT merchant FROM processors WHERE form_id=?", (item.get("id"),)).fetchone()
            if row:
                targets.append(("onboarding", row["merchant"], row["merchant"]))
        for kind, subject, merchant in targets:
            enqueue(conn, merchant, kind, subject, f"finix:{event}:{kind}:{subject}")
    return "", 204


SCOPES = {"links:write", "links:read", "transactions:read", "refunds:write"}


def authorize(scope):
    token = request.headers.get("Authorization", "").removeprefix("Bearer ")
    if not token.startswith("pl_") or not 24 <= len(token) <= 120:
        abort(401)
    with db(write=True) as conn:
        row = conn.execute("SELECT * FROM api_keys WHERE digest=? AND revoked IS NULL",
                           (digest(token),)).fetchone()
        if not row:
            abort(401)
        allowed = rate(conn, "api:" + row["id"], 120)
    if not allowed:
        abort(429)
    if scope not in row["scopes"].split():
        abort(403)
    return row["merchant"]


def payload():
    body = request.get_json()
    if not isinstance(body, dict):
        abort(400)
    return body


def idempotency(conn, merchant, operation, body):
    key = request.headers.get("Idempotency-Key", "")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", key):
        raise PaymentError("idempotency_key_required", 400)
    fingerprint = digest(dump(body))
    prior = conn.execute("SELECT * FROM api_operations WHERE merchant=? AND operation=? AND idem_key=?",
                         (merchant, operation, key)).fetchone()
    if prior and prior["fingerprint"] != fingerprint:
        raise PaymentError("idempotency_key_reused")
    return key, fingerprint, prior["result"] if prior else None


def api_result(conn, merchant, operation, key, fingerprint, result):
    conn.execute("INSERT INTO api_operations VALUES (?,?,?,?,?)", (merchant, operation, key, fingerprint, result))


def payment_json(row):
    status = row["status"]
    if status == "open" and row["expires"] and row["expires"] <= now():
        status = "expired"
    return {"id": row["id"], "status": status, "amount_minor": row["cents"], "currency": row["currency"],
            "description": row["description"], "external_reference": row["external_reference"],
            "expires_at": row["expires"], "payment_url": current_app.config["PUBLIC_BASE_URL"] + "/p/" + row["public_key"]}


def scope_row(conn, table, merchant, identifier):
    row = jobs.scoped(conn, table, merchant, identifier)
    if row is None:
        abort(404)
    return row


@api.post("/payment-links")
def links_create():
    merchant = authorize("links:write")
    body = payload()
    amount, currency, description = (body.get(key) for key in ("amount_minor", "currency", "description"))
    reference, customer = body.get("external_reference"), body.get("customer_reference")
    expiry = body.get("expires_in", 7 * 86400)
    if (type(amount) is not int or not 1 <= amount <= 999999999 or currency not in ("USD", "CAD") or
            not isinstance(description, str) or not 1 <= len(description.strip()) <= 160 or
            type(expiry) is not int or not 120 <= expiry <= 30 * 86400 or
            any(item is not None and (not isinstance(item, str) or not 1 <= len(item) <= 128)
                for item in (reference, customer))):
        raise PaymentError("invalid_payment_request", 400)
    with db(write=True) as conn:
        merchant_lock(conn, merchant)
        key, fingerprint, prior = idempotency(conn, merchant, "create", body)
        if prior:
            return jsonify(payment_json(scope_row(conn, "payment_requests", merchant, prior))), 200
        if reference and conn.execute("SELECT 1 FROM payment_requests WHERE merchant=? AND external_reference=?",
                                      (merchant, reference)).fetchone():
            raise PaymentError("external_reference_already_exists")
        row = create_request(conn, merchant, amount, currency, description.strip(), reference=reference,
                             expires=now() + expiry)
        if customer:
            conn.execute("UPDATE payment_requests SET customer_id=? WHERE id=?", (customer, row["id"]))
        api_result(conn, merchant, "create", key, fingerprint, row["id"])
        return jsonify(payment_json(row)), 201


@api.get("/payment-links/<identifier>")
def links_get(identifier):
    merchant = authorize("links:read")
    with db() as conn:
        row = scope_row(conn, "payment_requests", merchant, identifier)
        transactions = conn.execute("SELECT id FROM transactions WHERE merchant=? AND payment=? ORDER BY created",
                                    (merchant, identifier)).fetchall()
        return jsonify(payment_json(row) | {"transaction_ids": [tx["id"] for tx in transactions]})


@api.post("/payment-links/<identifier>/cancel")
def links_cancel(identifier):
    merchant = authorize("links:write")
    body = payload()
    with db(write=True) as conn:
        merchant_lock(conn, merchant)
        row = scope_row(conn, "payment_requests", merchant, identifier)
        operation = "cancel:" + identifier
        key, fingerprint, prior = idempotency(conn, merchant, operation, body)
        if not prior:
            if row["status"] != "open" or jobs.active_checkout(conn, row):
                raise PaymentError("payment_not_cancellable")
            conn.execute("UPDATE payment_requests SET status='cancelled' WHERE id=?", (identifier,))
            jobs.event(conn, row, "payment.cancelled", identifier)
            audit(conn, merchant, "payment_cancelled", identifier)
            api_result(conn, merchant, operation, key, fingerprint, identifier)
        return jsonify(payment_json(scope_row(conn, "payment_requests", merchant, identifier)))


@api.get("/transactions/<identifier>")
def transactions_get(identifier):
    merchant = authorize("transactions:read")
    with db() as conn:
        row = scope_row(conn, "transactions", merchant, identifier)
        refunds = conn.execute("SELECT id,cents,status FROM refunds WHERE merchant=? AND tx=? ORDER BY requested",
                               (merchant, identifier)).fetchall()
    return jsonify(id=row["id"], payment_id=row["payment"], processor_id=row["provider_id"],
                   amount_minor=row["cents"], currency=row["currency"], method=row["method"],
                   status=row["status"], accounting_id=row["accounting_id"],
                   refunds=[dict(refund) for refund in refunds])


@api.post("/transactions/<identifier>/refund")
def refund_create(identifier):
    merchant = authorize("refunds:write")
    body = payload()
    cents = body.get("amount_minor")
    if type(cents) is not int or cents < 1:
        raise PaymentError("invalid_refund_amount", 400)
    with db(write=True) as conn:
        merchant_lock(conn, merchant)
        tx = scope_row(conn, "transactions", merchant, identifier)
        operation = "refund:" + identifier
        key, fingerprint, prior = idempotency(conn, merchant, operation, body)
        if prior:
            return jsonify(dict(scope_row(conn, "refunds", merchant, prior))), 200
        if tx["status"] != "paid" or tx["method"] != "card":
            raise PaymentError("transaction_not_refundable")
        reserved = conn.execute("SELECT COALESCE(SUM(cents),0) AS total FROM refunds WHERE merchant=? AND tx=? "
                                "AND status<>'failed'", (merchant, identifier)).fetchone()["total"]
        if reserved + cents > tx["cents"]:
            raise PaymentError("refund_exceeds_payment")
        rid = str(uuid.uuid4())
        conn.execute("INSERT INTO refunds(id,merchant,tx,cents,status,requested) VALUES (?,?,?,?,'requested',?)",
                     (rid, merchant, identifier, cents, now()))
        enqueue(conn, merchant, "refund", rid, "refund:" + rid)
        audit(conn, merchant, "refund_requested", rid)
        api_result(conn, merchant, operation, key, fingerprint, rid)
        return jsonify(id=rid, status="requested", amount_minor=cents), 202


def admin_only(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        token = current_app.config["ADMIN_TOKEN"]
        if not token:
            abort(404)
        if not session.get("operator") or not secure_compare(session["operator"], keyed("ops:" + token)):
            return redirect(url_for("web.ops_signin"))
        return view(*args, **kwargs)
    return wrapped


@web.route("/ops/sign-in", methods=["GET", "POST"])
def ops_signin():
    token = current_app.config["ADMIN_TOKEN"]
    if not token:
        abort(404)
    if request.method == "POST":
        with db(write=True) as conn:
            allowed = rate(conn, "ops:" + (request.remote_addr or ""), 6)
        if not allowed:
            abort(429)
        if secure_compare(request.form.get("token", ""), token):
            session.clear()
            session.permanent = True
            session["operator"] = keyed("ops:" + token)
            return redirect(url_for("web.ops"))
        return render_template("account.html", operator=True, error="The operator credential was incorrect."), 401
    return render_template("account.html", operator=True)


@web.get("/ops")
@admin_only
def ops():
    term = request.args.get("q", "")[:120]
    order = {"name": "m.name", "recent": "m.created DESC", "status": "p.status"}.get(
        request.args.get("sort", ""), "m.name")
    try:
        page = max(1, min(10000, int(request.args.get("page", "1"))))
    except ValueError:
        page = 1
    from datetime import datetime, timezone
    period = int(datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    with db() as conn:
        merchants = conn.execute(
            "SELECT m.id,m.name,m.email,p.status,p.provider_merchant,c.status AS qbo FROM merchants m "
            "LEFT JOIN processors p ON p.merchant=m.id LEFT JOIN connections c ON c.merchant=m.id "
            "AND c.adapter='quickbooks' WHERE lower(m.name) LIKE ? OR lower(m.email) LIKE ? "
            f"ORDER BY {order},m.id LIMIT 26 OFFSET ?", ("%" + term.lower() + "%", "%" + term.lower() + "%",
                                                           (page - 1) * 25),
        ).fetchall()
        totals = conn.execute(
            "SELECT currency,COUNT(*) AS count,SUM(cents) AS volume,SUM(estimated_fee) AS fees,"
            "SUM(estimated_cost) AS costs,SUM(estimated_residual) AS residual FROM transactions "
            "WHERE status='paid' AND method<>'demo' AND created>=? GROUP BY currency", (period,),
        ).fetchall()
        issues = conn.execute(
            "SELECT j.kind,j.status,j.error,j.subject,m.name FROM jobs j JOIN merchants m ON j.merchant=m.id "
            "WHERE j.status IN ('review','dispatching') OR (j.status='ready' AND j.error IS NOT NULL) "
            "ORDER BY j.due DESC LIMIT 50",
        ).fetchall()
        statements = conn.execute("SELECT * FROM billing_statements ORDER BY month DESC,statement_id LIMIT 24").fetchall()
        adjustments = conn.execute("SELECT m.name,a.action,a.subject FROM audit_events a JOIN merchants m "
                                   "ON a.merchant=m.id WHERE a.action IN ('refund_accounting_review',"
                                   "'accounting_adjustment_required','finix_dispute_review') ORDER BY a.created DESC LIMIT 30").fetchall()
        provider_fees = conn.execute("SELECT f.currency,f.category,SUM(f.amount) AS total FROM transaction_fees f "
                                     "JOIN transactions t ON t.id=f.tx AND t.merchant=f.merchant "
                                     "WHERE t.created>=? GROUP BY f.currency,f.category", (period,)).fetchall()
        display = [(row, latest(conn, row["id"])) for row in merchants[:25]]
    return render_template("ops.html", merchants=display, totals=totals, issues=issues, statements=statements,
                           term=term, page=page, has_more=len(merchants) > 25, adjustments=adjustments,
                           provider_fees=provider_fees, sort=request.args.get("sort", "name"))


def bounded_int(fields, name, maximum, default=0):
    value = fields.get(name, default)
    if type(value) is bool or not re.fullmatch(r"[0-9]{1,12}", str(value)) or int(value) > maximum:
        raise ValueError(name)
    return int(value)


@web.route("/ops/pricing/<merchant>", methods=["GET", "POST"])
@admin_only
def ops_price(merchant):
    scenario = None
    error = None
    with db(write=request.method == "POST") as conn:
        seller = (merchant_lock(conn, merchant) if request.method == "POST" else
                  conn.execute("SELECT * FROM merchants WHERE id=?", (merchant,)).fetchone())
        if not seller:
            abort(404)
        price = latest(conn, merchant)
        if request.method == "POST":
            fields = request.form
            try:
                rates = {name: bounded_int(fields, name, 10000 if name.endswith("bps") else 100000)
                         for name in ("card_bps", "card_fixed", "ach_bps", "ach_fixed")}
                costs = {name: bounded_int(fields, name, 10000 if name.endswith("bps") else 100000000)
                         for name in ASSUMPTIONS if fields.get(name, "") != ""}
                strategy = fields.get("strategy", "")
                terms = fields.get("terms_url", "")
                parsed = urlsplit(terms)
                if strategy not in STRATEGIES or parsed.scheme != "https" or not parsed.netloc or parsed.username:
                    raise ValueError("strategy or terms")
                proposed = rates | {"strategy": strategy, "costs": dump(costs), "terms_url": terms}
                if fields.get("action") == "compare":
                    scenario = monthly(proposed, bounded_int(fields, "volume", 10**11),
                                       bounded_int(fields, "count", 10**7), bounded_int(fields, "current_bps", 10000),
                                       bounded_int(fields, "current_fixed", 100000),
                                       bounded_int(fields, "current_monthly", 10**8))
                    price = proposed
                else:
                    identifier = str(uuid.uuid4())
                    conn.execute("INSERT INTO pricing(id,merchant,strategy,card_bps,card_fixed,ach_bps,ach_fixed,"
                                 "costs,terms_url,created) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                 (identifier, merchant, strategy, *rates.values(), dump(costs), terms, max(now(), price["created"] + 1) if price else now()))
                    audit(conn, merchant, "pricing_proposed", identifier)
                    return redirect(url_for("web.ops"))
            except ValueError:
                error = "Review the amounts, terms URL and pricing strategy."
    import simplejson
    return render_template("pricing.html", seller=seller, price=price, error=error, scenario=scenario,
                           assumptions=sorted(ASSUMPTIONS), costs=simplejson.loads(price["costs"]) if price else {},
                           submitted=request.form)


@click.command("migrate")
def migrate_command():
    migrate()
    click.echo("Schema is current.")


@click.command("worker")
@click.option("--once", is_flag=True)
def worker_command(once):
    with db() as conn:
        check_environment(conn)
    jobs.worker(once)


@click.command("issue-key")
@click.argument("merchant_email")
@click.option("--scope", multiple=True, type=click.Choice(sorted(SCOPES)), required=True)
def issue_key(merchant_email, scope):
    identifier, token = new_key(), "pl_" + secrets.token_urlsafe(36)
    with db(write=True) as conn:
        row = conn.execute("SELECT id FROM merchants WHERE email=?", (merchant_email.lower(),)).fetchone()
        if not row:
            raise click.ClickException("Merchant not found")
        conn.execute("INSERT INTO api_keys(id,merchant,digest,scopes,created) VALUES (?,?,?,?,?)",
                     (identifier, row["id"], digest(token), " ".join(scope), now()))
        audit(conn, row["id"], "api_key_issued", identifier)
    click.echo("Key ID: " + identifier)
    click.echo(token)


@click.command("revoke-key")
@click.argument("identifier")
def revoke_key(identifier):
    with db(write=True) as conn:
        row = conn.execute("SELECT merchant FROM api_keys WHERE id=?", (identifier,)).fetchone()
        if not row:
            raise click.ClickException("API key not found")
        conn.execute("UPDATE api_keys SET revoked=? WHERE id=?", (now(), identifier))
        audit(conn, row["merchant"], "api_key_revoked", identifier)


@click.command("webhook-target")
@click.argument("merchant_email")
@click.argument("url")
def webhook_target(merchant_email, url):
    parsed = urlsplit(url)
    allowed = {item.strip() for item in (current_app.config["OUTBOUND_WEBHOOK_HOSTS"] or "").split(",")}
    if parsed.scheme != "https" or parsed.netloc not in allowed or parsed.fragment:
        raise click.ClickException("Expected HTTPS URL with an approved hostname")
    secret = new_key()
    with db(write=True) as conn:
        row = conn.execute("SELECT id FROM merchants WHERE email=?", (merchant_email.lower(),)).fetchone()
        if not row:
            raise click.ClickException("Merchant not found")
        conn.execute("INSERT INTO webhook_destinations VALUES (?,?,?) ON CONFLICT(merchant) DO UPDATE "
                     "SET url=excluded.url,secret=excluded.secret", (row["id"], url, encrypt(secret)))
        audit(conn, row["id"], "webhook_destination_updated", row["id"])
    click.echo(secret)


@click.command("import-statement")
@click.argument("statement")
@click.argument("month")
@click.argument("currency", type=click.Choice(["USD", "CAD"]))
@click.option("--confirmed-minor", type=int, required=True)
@click.option("--fees-minor", type=int)
@click.option("--costs-minor", type=int)
def import_statement(statement, month, currency, confirmed_minor, fees_minor, costs_minor):
    if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month) or not re.fullmatch(r"[\w-]{1,120}", statement):
        raise click.ClickException("Enter the official statement identifier and YYYY-MM")
    with db(write=True) as conn:
        result = conn.execute("INSERT INTO billing_statements VALUES (?,?,?,?,?,?,?) "
                              "ON CONFLICT(statement_id,currency) DO NOTHING",
                              (statement, month, currency, confirmed_minor, fees_minor, costs_minor, now()))
        if not result.rowcount:
            raise click.ClickException("A statement with this identifier and currency already exists")
        audit(conn, None, "finix_statement_imported", statement)


@click.command("set-ach")
@click.argument("merchant_email")
@click.argument("state", type=click.Choice(["enable", "disable"]))
def set_ach(merchant_email, state):
    with db(write=True) as conn:
        row = conn.execute("SELECT id FROM merchants WHERE email=?", (merchant_email.lower(),)).fetchone()
        if not row:
            raise click.ClickException("Merchant not found")
        conn.execute("UPDATE merchants SET allow_ach=? WHERE id=?", (int(state == "enable"), row["id"]))
        audit(conn, row["id"], "ach_" + state, row["id"])


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000)
