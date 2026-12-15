"""Provider-contract and end-to-end tests with deterministic HTTP mocks."""
import hashlib
import hmac
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import simplejson
from cryptography.fernet import Fernet

import jobs
from app import create_app
from integrations import ProviderError, QuickBooks
from processors import Finix
from revenue import estimate, monthly
from security import decrypt, digest, encrypt, keyed, signature
from storage import db, enqueue, migrate, now


class DemoTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = create_app({"DATABASE": temp.name + "/test.db", "TESTING": True, "ADMIN_TOKEN": "ops-test"})
        self.client = self.app.test_client()

    def token(self, client=None):
        with (client or self.client).session_transaction() as session:
            return session["csrf"]

    def register(self, email="owner@example.com", client=None):
        client = client or self.client
        client.get("/setup/register")
        response = client.post("/setup/register", data={"csrf": self.token(client), "name": "Fieldwork Studio",
                                                       "email": email, "password": "test-password-long"})
        self.assertEqual(response.status_code, 302)
        with client.session_transaction() as session:
            return session["merchant"]

    def key(self, merchant, scopes="links:write links:read transactions:read refunds:write"):
        token = "pl_demo_" + merchant
        with self.app.app_context(), db(write=True) as conn:
            conn.execute("INSERT INTO api_keys(id,merchant,digest,scopes,created) VALUES (?,?,?,?,?)",
                         (merchant, merchant, digest(token), scopes, now()))
        return {"Authorization": "Bearer " + token, "Idempotency-Key": "request-123"}

    def create_link(self, headers, amount=1234):
        return self.client.post("/api/v1/payment-links", headers=headers, json={
            "description": "Invoice 104", "amount_minor": amount, "currency": "USD",
        })

    def test_demo_checkout_and_duplicate_protection(self):
        merchant = self.register()
        key = self.key(merchant)
        first = self.create_link(key)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(self.create_link(key).json, first.json)
        self.assertEqual(self.create_link(key, 200).status_code, 409)
        path = urlsplit(first.json["payment_url"]).path
        self.assertIn(b"$12.34", self.client.get(path).data)
        self.assertEqual(self.client.post(path, data={"csrf": self.token()}).status_code, 303)
        self.assertEqual(self.client.post(path, data={"csrf": self.token()}).status_code, 409)
        self.assertIn(b"Demo payment complete", self.client.get(path).data)
        with self.app.app_context(), db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM transactions").fetchone()["n"], 1)
            self.assertIsNone(conn.execute("SELECT 1 FROM jobs WHERE kind='accounting'").fetchone())

    def test_authentication_csrf_and_tenant_isolation(self):
        self.assertEqual(self.client.post("/setup/register").status_code, 400)
        merchant = self.register()
        key = self.key(merchant)
        payment = self.create_link(key).json
        stranger = self.register("stranger@example.com", self.app.test_client())
        other = self.key(stranger)
        path = "/api/v1/payment-links/" + payment["id"]
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get(path, headers=other).status_code, 404)
        self.assertEqual(self.client.post(path + "/cancel", headers=other, json={}).status_code, 404)
        self.assertEqual(self.client.post(path + "/cancel", headers=key, json={}).json["status"], "cancelled")
        self.assertEqual(self.client.post(path + "/cancel", headers=key, json={}).status_code, 200)
        self.assertEqual(self.client.get("/ops").status_code, 302)
        self.client.get("/setup/sign-in")
        bad = self.client.post("/setup/sign-in", data={"email": "owner@example.com", "password": "incorrect",
                                                       "csrf": self.token()})
        self.assertEqual(bad.status_code, 401)

    def test_sandbox_checkout_fallback_cannot_be_configured_in_demo_or_production(self):
        for mode in ("demo", "production"):
            with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, "only available in sandbox mode"):
                create_app({"PAYLINK_MODE": mode, "QBO_ENVIRONMENT": "production" if mode == "production" else "sandbox",
                            "FINIX_SANDBOX_TEST_MERCHANT": "aaaa0000-0000-0000-0000-000000000000"})

    def test_finix_registration_probe_does_not_accept_unsigned_events(self):
        endpoint = "/hooks/finix"
        self.assertEqual(self.client.post(endpoint).status_code, 204)
        self.assertEqual(self.client.post(endpoint, json={}).status_code, 204)
        self.assertEqual(self.client.post(endpoint, json={"id": "unsigned"}).status_code, 401)
        with self.app.app_context(), db() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM events").fetchone())

    def test_legacy_data_survives_idempotent_migration(self):
        with self.app.app_context(), db(write=True) as conn:
            conn.execute("INSERT INTO links(id,description,cents) VALUES ('legacy','Prototype',1200)")
        with self.app.app_context():
            migrate()
        response = self.client.get("/p/legacy")
        self.assertIn(b"Prototype", response.data)
        self.assertEqual(self.client.get("/healthz").status_code, 200)

    def test_negative_financial_margin(self):
        price = {"strategy": "interchange_dues", "card_bps": 25, "card_fixed": 10, "ach_bps": 100,
                 "ach_fixed": 25, "costs": '{"interchange_bps":200,"network_bps":15,"processor_bps":30,'
                                           '"processor_fixed":15,"monthly_account":250,"contract_share_bps":8000}'}
        self.assertEqual(estimate(price, 10000, "card"), (250, 260, -10))
        self.assertEqual(estimate(price, 10000, "ach"), (125, 0, 100))
        result = monthly(price, 10000, 1, 280, 30)
        self.assertEqual(result["savings"], 60)
        self.assertEqual(result["gross_residual"], -10)
        self.assertEqual(result["profitability"], -260)


@unittest.skipUnless(os.getenv("PAYLINK_TEST_POSTGRES"), "set PAYLINK_TEST_POSTGRES for PostgreSQL sandbox flow")
class SandboxTests(DemoTests):
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo

        self.database = os.environ["PAYLINK_TEST_POSTGRES"]
        self.schema = "test_" + os.urandom(8).hex()
        with psycopg.connect(self.database, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self.delete_schema)
        self.app = create_app({
            "TESTING": True, "PAYLINK_MODE": "sandbox", "DATABASE_URL": make_conninfo(
                self.database, options="-c search_path=" + self.schema),
            "SECRET_KEY": "sandbox-tests-secret-no-provider-access", "INTEGRATION_ENCRYPTION_KEY": Fernet.generate_key(),
            "PUBLIC_BASE_URL": "http://localhost:8000", "ADMIN_TOKEN": "ops-test",
            "FINIX_API_USERNAME": "finix-test-user", "FINIX_API_PASSWORD": "finix-test-pass",
            "FINIX_APPLICATION_ID": "APtest", "FINIX_WEBHOOK_SIGNING_KEY": "webhook-mock-key",
            "QBO_CLIENT_ID": "qbo-test-id", "QBO_CLIENT_SECRET": "qbo-test-secret",
            "QBO_REDIRECT_URI": "http://localhost:8000/auth/quickbooks/callback", "QBO_WEBHOOK_VERIFIER": "qbo-verifier",
            "SMTP_HOST": "mail.example.org", "EMAIL_FROM": "pay@example.org", "EMAIL_TEST_TO": "qa@example.org",
        })
        self.client = self.app.test_client()
        with self.app.app_context():
            migrate()

    def delete_schema(self):
        import psycopg
        from psycopg import sql
        with psycopg.connect(self.database, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))

    @unittest.skip("demo-specific test")
    def test_demo_checkout_and_duplicate_protection(self):
        pass

    @unittest.skip("legacy links are intentionally unavailable in sandbox")
    def test_legacy_data_survives_idempotent_migration(self):
        pass

    def transfer(self, state="SUCCEEDED", provider="TRtest", amount=1234):
        return {"id": provider, "type": "DEBIT", "merchant": "MUtest", "application": "APtest",
                "currency": "USD", "source": "PItest", "amount": amount, "state": state}

    def ready(self, ach=False):
        merchant = self.register()
        with self.app.app_context(), db(write=True) as conn:
            conn.execute("INSERT INTO processors(merchant,form_id,provider_merchant,identity_id,profile_id,"
                         "verified_name,status) VALUES (?,'obf_test','MUtest','IDtest','MPtest','Verified Business','APPROVED')",
                         (merchant,))
            if ach:
                conn.execute("UPDATE merchants SET allow_ach=1 WHERE id=?", (merchant,))
            conn.execute("INSERT INTO pricing VALUES ('price',?,'blended',275,30,100,25,"
                         "'{}','https://example.org/terms',?,?,?,'FPtest')", (merchant, now(), now(), now()))
        return merchant

    def wire(self, method, path, **kwargs):
        merchant = {"id": "MUtest", "application": "APtest", "merchant_profile": "MPtest",
                    "merchant_name": "Verified Business", "processor": "DUMMY_V1", "identity": "IDtest",
                    "onboarding_state": "APPROVED", "processing_enabled": True}
        if path == "/merchants/MUtest":
            return merchant
        if path == "/merchant_profiles/MPtest":
            return {"fee_profile": "FPtest"}
        if path == "/payment_links" and method == "POST":
            p = kwargs["payload"]
            self.assertFalse(p["is_multiple_use"])
            return {"id": "payment_link_test", "state": "ACTIVE", "is_multiple_use": False,
                    "is_authorization": False, "application_id": "APtest", "merchant_id": "MUtest",
                    "amount_details": p["amount_details"], "allowed_payment_methods": p["allowed_payment_methods"],
                    "link_url": "https://link.sandbox-payments-checkout.com/test",
                    "link_expires_at": datetime.fromtimestamp(now()+890, timezone.utc).isoformat()}
        if path == "/transfer_attempts":
            self.assertEqual(kwargs["params"], {"entity_id": "payment_link_test"})
            return {"_embedded": {"transfer_attempts": [{"merchant_id": "MUtest", "entity_id": "payment_link_test",
                                                         "transfer_id": "TRtest", "state": "SUCCEEDED"}]}}
        if path == "/transfers/TRtest":
            return self.transfer()
        if path == "/payment_instruments/PItest":
            return {"instrument_type": "PAYMENT_CARD"}
        if path == "/fees":
            return {"_embedded": {"fees": [{"id": "FEtest", "merchant": "MUtest", "linked_to": "TRtest",
                                            "amount": 9, "currency": "USD", "category": "PROCESSOR",
                                            "fee_type": "TEST_FEE", "fee_profile": "FPtest"}]}}
        raise AssertionError((method, path))

    def drain(self, kinds=(), limit=50):
        with self.app.app_context():
            for _ in range(limit):
                if not jobs.run_one():
                    break
            if kinds:
                placeholders = ",".join("?" for _ in kinds)
                with db(write=True) as conn:
                    conn.execute("UPDATE jobs SET due=0 WHERE status='ready' AND kind IN ("+placeholders+")", kinds)
                for _ in range(limit):
                    if not jobs.run_one():
                        break

    def signed_finix(self, data, timestamp=None):
        stamp = str(now() if timestamp is None else timestamp)
        material = simplejson.dumps(data).encode()
        value = hmac.new(b"webhook-mock-key", stamp.encode() + b":" + material, hashlib.sha256).hexdigest()
        return self.client.post("/hooks/finix", data=material, content_type="application/json",
                                headers={"Finix-Signature": f"timestamp={stamp}, sig={value}"})

    @patch.object(Finix, "request", autospec=True)
    def test_checkout_verification_replay_fees_and_refund(self, provider):
        provider.side_effect = lambda client, method, path, **kwargs: self.wire(method, path, **kwargs)
        merchant = self.ready()
        auth = self.key(merchant)
        payment = self.create_link(auth).json
        path = urlsplit(payment["payment_url"]).path
        self.assertIn(b"Verified Business", self.client.get(path).data)
        self.assertEqual(self.client.post(path, data={"csrf": self.token()}).status_code, 303)
        self.assertEqual(self.client.post(path, data={"csrf": self.token()}).status_code, 303)
        self.assertEqual(sum(call.args[2] == "/payment_links" for call in provider.call_args_list), 1)
        event = {"id": "event_test", "_embedded": {"transfer_attempts": [{"entity_id": "payment_link_test"}]}}
        self.assertEqual(self.client.post("/hooks/finix", json=event).status_code, 401)
        self.assertEqual(self.signed_finix(event, now() - 600).status_code, 401)
        self.assertEqual(self.signed_finix(event).status_code, 204)
        self.assertEqual(self.signed_finix(event).status_code, 204)
        self.drain(("fees",))
        with self.app.app_context(), db() as conn:
            tx = conn.execute("SELECT * FROM transactions").fetchone()
            self.assertEqual(tx["status"], "paid")
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"], 1)
            self.assertEqual(conn.execute("SELECT amount FROM transaction_fees").fetchone()["amount"], 9)
        self.assertIn(b"Payment confirmed", self.client.get(path).data)
        result = self.client.get("/api/v1/payment-links/" + payment["id"], headers=auth)
        self.assertEqual(result.json["transaction_ids"], [tx["id"]])
        endpoint = "/api/v1/transactions/" + tx["id"] + "/refund"
        first = self.client.post(endpoint, json={"amount_minor": 500}, headers=auth)
        self.assertEqual(first.status_code, 202)
        self.assertEqual(self.client.post(endpoint, json={"amount_minor": 500}, headers=auth).status_code, 200)
        original_wire = provider.side_effect
        def refund_wire(client, method, path, **kwargs):
            if path == "/transfers/TRtest/reversals":
                self.assertEqual(kwargs["payload"]["idempotency_id"], first.json["id"])
                return {"id": "TRrefund", "merchant": "MUtest", "type": "REVERSAL", "currency": "USD",
                        "amount": 500, "state": "SUCCEEDED", "parent_transfer": "TRtest"}
            return original_wire(client, method, path, **kwargs)
        provider.side_effect = refund_wire
        self.drain()
        with self.app.app_context(), db() as conn:
            self.assertEqual(conn.execute("SELECT status FROM refunds").fetchone()["status"], "completed")

    @patch.object(Finix, "request", autospec=True)
    def test_card_only_fallback_for_configured_sandbox_merchant(self, provider):
        merchant = self.ready(ach=True)
        with self.app.app_context(), db(write=True) as conn:
            conn.execute("UPDATE pricing SET effective=NULL,fee_profile=NULL WHERE merchant=?", (merchant,))

        def wire(client, method, path, **kwargs):
            if path == "/payment_links":
                self.assertEqual(kwargs["payload"]["allowed_payment_methods"], ["PAYMENT_CARD"])
            return self.wire(method, path, **kwargs)

        provider.side_effect = wire
        payment = self.create_link(self.key(merchant)).json
        path = urlsplit(payment["payment_url"]).path
        self.client.get(path)
        self.assertEqual(self.client.post(path, data={"csrf": self.token()}).status_code, 503)
        self.app.config["FINIX_SANDBOX_TEST_MERCHANT"] = merchant
        self.assertEqual(self.client.post(path, data={"csrf": self.token()}).status_code, 303)

        event = {"id": "event_fallback",
                 "_embedded": {"transfer_attempts": [{"entity_id": "payment_link_test"}]}}
        self.assertEqual(self.signed_finix(event).status_code, 204)
        self.drain(("fees",))
        with self.app.app_context(), db() as conn:
            checkout = conn.execute("SELECT pricing_verified FROM checkout_sessions").fetchone()
            tx = conn.execute("SELECT * FROM transactions").fetchone()
            self.assertEqual(checkout["pricing_verified"], 0)
            self.assertEqual(tx["status"], "paid")
            self.assertIsNone(tx["pricing_id"])
            self.assertIsNone(tx["estimated_fee"])
            self.assertIsNone(tx["estimated_residual"])

    @patch.object(Finix, "request", autospec=True)
    def test_ach_pending_paid_returned_and_wrong_amount(self, provider):
        mode = {"state": "PENDING", "amount": 999}
        def wire(client, method, path, **kw):
            if path == "/transfers/TRtest":
                return self.transfer(mode["state"], amount=mode["amount"])
            if path == "/payment_instruments/PItest":
                return {"instrument_type": "BANK_ACCOUNT"}
            if path == "/transfers/TRreturn":
                return self.transfer(provider="TRreturn") | {
                    "type": "REVERSAL", "subtype": "SYSTEM", "parent_transfer": "TRtest",
                }
            return self.wire(method, path, **kw)
        provider.side_effect = wire
        merchant = self.ready(ach=True)
        payment = self.create_link(self.key(merchant)).json
        path = urlsplit(payment["payment_url"]).path
        self.client.get(path)
        self.assertEqual(self.client.post(path, data={"csrf": self.token()}).status_code, 303)
        def send(identifier):
            self.signed_finix({"id": identifier, "_embedded": {"transfer_attempts": [{"entity_id": "payment_link_test"}]}})
            self.drain()
        send("event_mismatch")
        with self.app.app_context(), db() as conn:
            self.assertIsNone(conn.execute("SELECT * FROM transactions").fetchone())
        mode["amount"] = 1234
        send("event_pending")
        mode["state"] = "SUCCEEDED"
        send("event_success")
        self.signed_finix({"id": "event_return", "_embedded": {"transfers": [{
            "id": "TRreturn", "type": "REVERSAL", "subtype": "SYSTEM", "parent_transfer": "TRtest",
        }]}})
        self.drain()
        with self.app.app_context(), db() as conn:
            self.assertEqual(conn.execute("SELECT status FROM transactions").fetchone()["status"], "returned")
            self.assertIsNotNone(conn.execute("SELECT 1 FROM audit_events WHERE action='accounting_adjustment_required'").fetchone())

    @patch.object(Finix, "request", autospec=True)
    def test_onboarding_and_fee_profile_acceptance(self, provider):
        merchant = self.register()
        with self.app.app_context(), db(write=True) as conn:
            conn.execute("INSERT INTO pricing(id,merchant,strategy,card_bps,card_fixed,ach_bps,ach_fixed,costs,"
                         "terms_url,created) VALUES ('price',?,'interchange_dues',45,15,100,25,'{}',?,?)",
                         (merchant, "https://example.org/terms", now()))
        self.client.get("/setup")
        token = self.token()
        self.assertEqual(self.client.post("/setup/finix", data={"csrf": token}).status_code, 409)
        self.assertEqual(self.client.post("/setup/accept", data={"csrf": token, "price": "price",
                                                                "consent": "yes"}).status_code, 302)
        def wire(client, method, path, **kw):
            if path == "/onboarding_forms":
                self.assertEqual(kw["payload"]["merchant_processors"], [{"processor": "DUMMY_V1"}])
                self.assertEqual(kw["payload"]["onboarding_data"]["max_transaction_amount"], 100000)
                return {"id": "obf_test", "application_id": "APtest",
                        "onboarding_link": {"link_url": "https://sandbox.payments-dashboard.com/merchant-onboarding"}}
            if path == "/onboarding_forms/obf_test":
                return {"id": "obf_test", "application_id": "APtest", "identity_id": "IDtest", "status": "COMPLETED"}
            if path == "/identities/IDtest/merchants":
                return {"_embedded": {"merchants": [self.wire("GET", "/merchants/MUtest")]}}
            if path == "/fee_profiles":
                self.assertTrue(kw["payload"]["charge_interchange"])
                self.assertTrue(kw["payload"]["charge_dues_assessments"])
                return {"id": "FPtest"}
            if path == "/merchant_profiles/MPtest" and method == "PUT":
                self.assertEqual(kw["payload"], {"fee_profile": "FPtest"})
                return {}
            return self.wire(method, path, **kw)
        provider.side_effect = wire
        self.assertEqual(self.client.post("/setup/finix", data={"csrf": token}).status_code, 303)
        self.drain()
        self.client.post("/setup/refresh", data={"csrf": token})
        self.drain()
        with self.app.app_context(), db() as conn:
            self.assertEqual(conn.execute("SELECT status FROM processors").fetchone()["status"], "APPROVED")
            pricing = conn.execute("SELECT * FROM pricing").fetchone()
            self.assertEqual(pricing["fee_profile"], "FPtest")
            self.assertIsNotNone(pricing["effective"])

    @patch("jobs.send_email")
    @patch.object(Finix, "request", autospec=True)
    @patch.object(QuickBooks, "request", autospec=True)
    @patch.object(QuickBooks, "token")
    def test_qbo_oauth_invoice_delivery_and_accounting_retry(self, tokens, accounting, provider, sent_email):
        merchant = self.ready()
        self.client.get("/setup")
        csrf = self.token()
        start = self.client.post("/auth/quickbooks", data={"csrf": csrf})
        state = parse_qs(urlsplit(start.location).query)["state"][0]
        tokens.side_effect = [
            {"access": "oauth-access-old", "refresh": "oauth-refresh-old", "expires": now() - 1},
            {"access": "oauth-access-new", "refresh": "oauth-refresh-new", "expires": now() + 3600},
        ]
        callback = "/auth/quickbooks/callback?" + urlencode({"code": "provider-code", "realmId": "123", "state": state})
        self.assertEqual(self.client.get(callback).status_code, 302)
        self.assertEqual(self.client.get(callback).status_code, 400)
        self.client.post("/setup/preferences", data={"csrf": csrf, "email_opt_in": "yes"})
        provider.side_effect = lambda client, method, path, **kwargs: self.wire(method, path, **kwargs)
        writes = []
        invoice = {"Id": "104", "CustomerRef": {"value": "56"}, "DocNumber": "104", "Balance": "12.34",
                   "CurrencyRef": {"value": "USD"}, "EmailStatus": "EmailSent", "BillEmail": {"Address": "customer@example.org"}}
        def qbo(client, method, path, **kw):
            self.assertEqual(client.headers["Authorization"], "Bearer oauth-access-new")
            if path == "/invoice/104":
                return {"Invoice": invoice}
            if path == "/payment" and method == "POST":
                writes.append((kw["params"]["requestid"], kw["payload"]))
                if len(writes) == 1:
                    raise ProviderError("qbo", 503)
                return {"Payment": {"Id": "77"}}
            if path == "/payment/77":
                return {"Payment": writes[-1][1] | {"Id": "77"}}
            raise AssertionError((method, path))
        accounting.side_effect = qbo
        data = simplejson.dumps([{"id": "invoice-104-sent", "type": "qbo.invoice.updated.v1",
                                  "intuitentityid": "104", "intuitaccountid": "123"}]).encode()
        webhook_headers = {"intuit-signature": signature(b"qbo-verifier", data)}
        self.assertEqual(self.client.post("/hooks/quickbooks", data=data, content_type="application/json",
                                          headers=webhook_headers).status_code, 204)
        self.drain()
        email = sent_email.call_args.args[0]
        self.assertEqual(email["To"], "qa@example.org")
        with self.app.app_context(), db() as conn:
            row = conn.execute("SELECT * FROM payment_requests").fetchone()
            connection = conn.execute("SELECT * FROM connections").fetchone()
            self.assertEqual(decrypt(connection["credentials"])["refresh"], "oauth-refresh-new")
            self.assertEqual(connection["external_key"], keyed("realm:123"))
        path = "/p/" + row["public_key"]
        self.client.get(path)
        self.assertEqual(self.client.post(path, data={"csrf": csrf}).status_code, 303)
        self.signed_finix({"id": "event_test", "_embedded": {"transfer_attempts": [{"entity_id": "payment_link_test"}]}})
        self.drain(("accounting_post",))
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[0], writes[1])
        with self.app.app_context(), db() as conn:
            self.assertEqual(conn.execute("SELECT accounting_id FROM transactions").fetchone()["accounting_id"], "77")
            self.assertIsNotNone(conn.execute("SELECT 1 FROM audit_events WHERE action='accounting_verified'").fetchone())

    @patch("jobs.send_email")
    @patch.object(Finix, "request", autospec=True)
    @patch.object(QuickBooks, "request", autospec=True)
    def test_quickbooks_invoice_message_and_guarded_send(self, accounting, provider, smtp):
        merchant = self.ready()
        with self.app.app_context(), db(write=True) as conn:
            auth = encrypt({"access": "token", "refresh": "refresh", "expires": now() + 3600, "realm": "123"})
            conn.execute("INSERT INTO connections(merchant,adapter,external_key,credentials,status) "
                         "VALUES (?,'quickbooks',?,?,'connected')", (merchant, keyed("realm:123"), auth))
        self.client.get("/setup")
        csrf = self.token()
        original_memo = "Thanks for your business.\nYour reference is B42."
        invoice = {"Id": "104", "SyncToken": "0", "CustomerRef": {"value": "56"}, "DocNumber": "104",
                   "Balance": "12.34", "EmailStatus": "NotSet", "BillEmail": {"Address": "qa@example.org"},
                   "CustomerMemo": {"value": original_memo}}
        writes = []
        sends = []
        provider.side_effect = lambda client, method, path, **kwargs: self.wire(method, path, **kwargs)

        def quickbooks(client, method, path, **kwargs):
            if path == "/query":
                return {"QueryResponse": {"Invoice": [invoice]}}
            if path == "/invoice/104":
                return {"Invoice": invoice}
            if path == "/invoice" and method == "POST":
                edit = kwargs["payload"]
                self.assertEqual(set(edit), {"Id", "SyncToken", "sparse", "CustomerMemo"})
                self.assertTrue(edit["sparse"])
                self.assertEqual(edit["SyncToken"], invoice["SyncToken"])
                # The URL must already resolve when QuickBooks receives it.
                with db() as conn:
                    self.assertIsNotNone(conn.execute("SELECT id FROM payment_requests WHERE invoice_id='104'").fetchone())
                writes.append(edit)
                invoice.update(CustomerMemo=edit["CustomerMemo"], SyncToken=str(len(writes)))
                return {"Invoice": invoice}
            if path == "/invoice/104/send" and method == "POST":
                self.assertEqual(kwargs["params"], {"sendTo": "qa@example.org"})
                self.assertEqual(kwargs["headers"], {"Content-Type": "application/octet-stream"})
                sends.append(invoice["CustomerMemo"]["value"])
                invoice["EmailStatus"] = "EmailSent"
                return {"Invoice": invoice}
            raise AssertionError((method, path))

        accounting.side_effect = quickbooks
        self.assertEqual(self.client.post("/setup/preferences", data={
            "csrf": csrf, "invoice_delivery": "on_invoice",
        }).status_code, 302)
        self.drain()
        with self.app.app_context(), db() as conn:
            payment = conn.execute("SELECT * FROM payment_requests WHERE merchant=?", (merchant,)).fetchone()
        expected = original_memo + "\nPay securely with Magnus: http://localhost:8000/p/" + payment["public_key"]
        self.assertEqual(invoice["CustomerMemo"]["value"], expected)
        self.assertIn(b"Send through QuickBooks", self.client.get("/setup").data)
        self.assertEqual(self.client.get("/p/" + payment["public_key"]).status_code, 200)

        send_path = f"/setup/invoices/{payment['id']}/send"
        invoice["CustomerMemo"]["value"] = original_memo
        self.assertEqual(self.client.post(send_path, data={"csrf": csrf}).status_code, 302)
        self.drain()
        self.assertEqual(sends, [])
        with self.app.app_context(), db(write=True) as conn:
            enqueue(conn, merchant, "invoice", "104", "draft-edited")
            enqueue(conn, merchant, "invoice", "104", "draft-edited-retry")
        self.drain()
        self.assertEqual(len(writes), 2)
        self.assertEqual(self.client.post(send_path, data={"csrf": csrf}).status_code, 302)
        self.assertEqual(self.client.post(send_path, data={"csrf": csrf}).status_code, 302)
        self.drain()
        self.assertEqual(sends, [expected])
        self.assertEqual(self.client.post(send_path, data={"csrf": csrf}).status_code, 409)
        smtp.assert_not_called()

    @patch.object(QuickBooks, "request", autospec=True)
    def test_default_message_link_resolves_sent_invoice_without_worker(self, accounting):
        merchant = self.ready()
        with self.app.app_context(), db(write=True) as conn:
            auth = encrypt({"access": "token", "refresh": "refresh", "expires": now() + 3600, "realm": "123"})
            conn.execute("INSERT INTO connections(merchant,adapter,external_key,credentials,status) "
                         "VALUES (?,'quickbooks',?,?,'connected')", (merchant, keyed("realm:123"), auth))
        self.client.get("/setup")
        csrf = self.token()
        self.assertEqual(self.client.post("/setup/preferences", data={
            "csrf": csrf, "invoice_delivery": "default_message",
        }).status_code, 302)
        with self.app.app_context(), db() as conn:
            portal = conn.execute("SELECT public_key FROM invoice_portals WHERE merchant=?", (merchant,)).fetchone()
        path = "/pay/" + portal["public_key"]
        self.assertIn(path.encode(), self.client.get("/setup").data)
        self.assertIn(b"Original invoice total", self.client.get(path).data)
        invoice = {"Id": "104", "DocNumber": "O'104", "Balance": "8.34", "TotalAmt": "12.34",
                   "CustomerRef": {"value": "56"}, "EmailStatus": "EmailSent",
                   "BillEmail": {"Address": "customer@example.org"}}
        rows = [invoice]

        def provider(client, method, path, **kwargs):
            self.assertEqual(client.base, "https://sandbox-quickbooks.api.intuit.com/v3/company/123")
            self.assertEqual((method, path), ("GET", "/query"))
            self.assertEqual(kwargs["params"]["query"], "SELECT * FROM Invoice WHERE DocNumber = 'O\\'104' MAXRESULTS 2")
            return {"QueryResponse": {"Invoice": rows}}

        accounting.side_effect = provider
        form = {"csrf": csrf, "invoice_number": "O'104", "invoice_email": "Customer@example.org", "invoice_total": "12.34"}
        wrong_email = self.client.post(path, data=form | {"invoice_email": "other@example.org"})
        self.assertEqual(wrong_email.status_code, 404)
        self.assertEqual(self.client.post(path, data=form | {"invoice_total": "8.34"}).data, wrong_email.data)
        invoice["EmailStatus"] = "NotSet"
        self.assertEqual(self.client.post(path, data=form).data, wrong_email.data)
        invoice["EmailStatus"] = "EmailSent"
        rows.append(invoice | {"Id": "105"})
        self.assertEqual(self.client.post(path, data=form).data, wrong_email.data)
        rows.pop()
        found = self.client.post(path, data=form)
        self.assertEqual(found.status_code, 303)
        self.assertEqual(self.client.post(path, data=form).location, found.location)
        self.assertIn(b"$8.34", self.client.get(found.location).data)
        invoice["Balance"] = "0.00"
        self.assertEqual(self.client.post(path, data=form).data, wrong_email.data)
        self.client.post("/setup/preferences", data={"csrf": csrf, "invoice_delivery": "off"})
        self.assertEqual(self.client.get(path).status_code, 404)
        self.client.post("/setup/preferences", data={"csrf": csrf, "invoice_delivery": "default_message"})
        self.assertEqual(self.client.get(path).status_code, 200)

    def test_finix_http_transport_environment_and_version(self):
        from unittest.mock import Mock
        response = Mock(status_code=200, content=b'{"id":"MUtest","application":"APtest"}',
                        headers={"Finix-Version": "2022-02-01"})
        with self.app.app_context(), patch("integrations.requests.request", return_value=response) as request:
            self.assertEqual(Finix().merchant("MUtest")["id"], "MUtest")
        args, kwargs = request.call_args
        self.assertEqual(args, ("GET", "https://finix.sandbox-payments-api.com/merchants/MUtest"))
        self.assertEqual(kwargs["auth"], ("finix-test-user", "finix-test-pass"))
        self.assertEqual(kwargs["headers"]["Finix-Version"], "2022-02-01")
        self.assertFalse(kwargs["allow_redirects"])

    def test_concurrent_api_idempotency_and_migration_mode(self):
        auth = self.key(self.register())
        def send(_):
            return self.app.test_client().post("/api/v1/payment-links", headers=auth, json={
                "description": "Concurrent invoices", "amount_minor": 1234, "currency": "CAD"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(send, range(2)))
        self.assertEqual(sorted(r.status_code for r in results), [200, 201])
        self.assertEqual(results[0].json["id"], results[1].json["id"])
        with self.app.app_context():
            migrate()
            self.app.config["PAYLINK_MODE"] = "production"
            with self.assertRaises(RuntimeError):
                migrate()
        self.assertEqual(self.client.get("/healthz").status_code, 503)


if __name__ == "__main__":
    unittest.main()
