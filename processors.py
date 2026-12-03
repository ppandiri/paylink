"""Hosted processor contract and Finix API adapter."""
import re
from typing import Protocol
from urllib.parse import urlsplit

from flask import current_app

from integrations import ProviderError, ReviewRequired, call


class Processor(Protocol):
    def onboard(self, merchant, terms, existing=None, price_id=None): ...
    def merchant(self, merchant_id): ...
    def create_fee_profile(self, price): ...
    def assign_fee_profile(self, profile, fee): ...
    def checkout(self, merchant_id, payment, methods, minutes): ...
    def payment_link(self, link): ...
    def attempts(self, link): ...
    def transaction(self, provider_id): ...
    def refund(self, transaction, cents, identifier): ...
    def fees(self, transaction): ...


class Finix:
    capabilities = frozenset({"hosted_onboarding", "fee_profiles", "card_checkout", "us_ach_checkout",
                              "transfer_attempts", "card_refunds", "transfer_fees", "transfer_webhooks"})

    def __init__(self):
        cfg = current_app.config
        self.application = cfg["FINIX_APPLICATION_ID"]
        self.credentials = cfg["FINIX_API_USERNAME"], cfg["FINIX_API_PASSWORD"]
        if not all(self.credentials) or not self.application:
            raise ProviderError("finix", 503, "credentials_required")
        self.sandbox = cfg["FINIX_ENVIRONMENT"] == "sandbox"
        env = "sandbox" if self.sandbox else "live"
        self.base = f"https://finix.{env}-payments-api.com"
        self.processor_name = cfg["FINIX_PROCESSOR"] or ("DUMMY_V1" if self.sandbox else "FINIX_V1")
        self.origin = cfg["PUBLIC_BASE_URL"]
        self.max_transaction_minor = cfg["FINIX_MAX_TRANSACTION_MINOR"]

    @staticmethod
    def identifier(value):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{2,100}", value):
            raise ReviewRequired("invalid_finix_resource")
        return value

    def request(self, method, path, **kwargs):
        return call("finix", method, self.base + path, auth=self.credentials,
                    headers={"Finix-Version": "2022-02-01"}, **kwargs)[0]

    def rows(self, path, name, params):
        rows = []
        for _ in range(20):
            data = self.request("GET", path, params=params)
            rows.extend(data["_embedded"][name])
            cursor = data.get("page", {}).get("next_cursor")
            if not cursor:
                return rows
            params = params | {"after_cursor": cursor}
        raise ReviewRequired("finix_pagination_limit")

    def hosted_url(self, url, onboarding=False):
        parts = urlsplit(url)
        if onboarding:
            allowed = {"sandbox.payments-dashboard.com"} if self.sandbox else {
                "finix.payments-dashboard.com", "www.payments-dashboard.com", "payments-dashboard.com"
            }
        else:
            allowed = {"link.sandbox-payments-checkout.com", "link.sandbox-payment-form.com"} if self.sandbox else {
                "link.payments-checkout.com", "link.live-payments-checkout.com"
            }
        if parts.scheme != "https" or parts.netloc not in allowed:
            raise ReviewRequired("unexpected_finix_host")
        return url

    def onboard(self, merchant, terms, existing=None, price_id=None):
        details = {
            "return_url": self.origin + "/setup", "expired_session_url": self.origin + "/setup",
            "fee_details_url": self.origin + "/setup/pricing/" + self.identifier(price_id),
            "terms_of_service_url": terms,
            "expiration_in_minutes": 60,
        }
        if existing:
            row = self.request("POST", "/onboarding_forms/" + self.identifier(existing) + "/links",
                               payload=details)
            return existing, self.hosted_url(row["link_url"], onboarding=True)
        row = self.request("POST", "/onboarding_forms", payload={
            "merchant_processors": [{"processor": self.processor_name}],
            "onboarding_link_details": details,
            "onboarding_data": {
                "max_transaction_amount": self.max_transaction_minor,
                "entity": {"business_name": merchant["name"][:60], "email": merchant["email"]},
            },
            "tags": {"paylink_merchant": merchant["id"]},
        })
        if row.get("application_id") != self.application:
            raise ReviewRequired("finix_application_mismatch")
        return self.identifier(row["id"]), self.hosted_url(row["onboarding_link"]["link_url"], onboarding=True)

    def onboarding_state(self, form_id):
        form = self.request("GET", "/onboarding_forms/" + self.identifier(form_id))
        if form.get("application_id") != self.application or form.get("id") != form_id:
            raise ReviewRequired("finix_form_mismatch")
        identity = form.get("identity_id")
        if not identity:
            return form["status"], None
        rows = self.rows("/identities/" + self.identifier(identity) + "/merchants", "merchants", {})
        matches = [row for row in rows if row.get("application") == self.application
                   and row.get("identity") == identity and row.get("processor") == self.processor_name]
        if len(matches) > 1:
            raise ReviewRequired("multiple_finix_merchants")
        if not matches:
            return "PROVISIONING", None
        row = self.merchant(matches[0]["id"])
        return self.status(row), row

    @staticmethod
    def status(row):
        if row.get("is_terminated"):
            return "DISCONNECTED"
        state = row["onboarding_state"]
        return "PROCESSING_DISABLED" if state == "APPROVED" and not row.get("processing_enabled") else state

    def merchant(self, merchant_id):
        row = self.request("GET", "/merchants/" + self.identifier(merchant_id))
        if row.get("application") != self.application or row.get("id") != merchant_id:
            raise ReviewRequired("finix_merchant_mismatch")
        return row

    def create_fee_profile(self, price):
        row = self.request("POST", "/fee_profiles", payload={
            "basis_points": price["card_bps"], "fixed_fee": price["card_fixed"],
            "ach_basis_points": price["ach_bps"], "ach_fixed_fee": price["ach_fixed"],
            "charge_interchange": price["strategy"] != "blended",
            "charge_dues_assessments": price["strategy"] == "interchange_dues",
        })
        return self.identifier(row["id"])

    def assign_fee_profile(self, profile, fee):
        path = "/merchant_profiles/" + self.identifier(profile)
        self.request("PUT", path, payload={"fee_profile": self.identifier(fee)})
        if self.fee_profile(profile) != fee:
            raise ReviewRequired("finix_fee_profile_assignment_unverified")

    def fee_profile(self, profile):
        return self.request("GET", "/merchant_profiles/" + self.identifier(profile)).get("fee_profile")

    def checkout(self, merchant_id, payment, methods, minutes):
        return_url = self.origin + "/p/" + payment["public_key"] + "/return"
        cfg = current_app.config
        row = self.request("POST", "/payment_links", payload={
            "merchant_id": self.identifier(merchant_id), "application_id": self.application,
            "nickname": "Paylink invoice", "payment_frequency": "ONE_TIME",
            "is_multiple_use": False, "is_authorization": False, "allowed_payment_methods": methods,
            "amount_details": {"amount_type": "FIXED", "total_amount": payment["cents"],
                               "currency": payment["currency"]},
            "additional_details": {
                "expiration_in_minutes": minutes, "collect_name": False, "collect_email": False,
                "terms_of_service_url": cfg["CHECKOUT_TERMS_URL"] or self.origin + "/terms",
                "success_return_url": return_url, "unsuccessful_return_url": return_url,
                "expired_session_url": return_url,
            },
            "branding": {"brand_color": "#17694A", "accent_color": "#F0F2EF", "button_font_color": "#FFFFFF",
                         "logo": self.origin + "/static/mark.svg", "icon": self.origin + "/static/mark.svg",
                         "logo_alternative_text": "Paylink"},
            "tags": {"paylink_payment": payment["id"]},
        })
        amount = row["amount_details"]
        if (row.get("application_id") != self.application or row.get("merchant_id") != merchant_id or
                row.get("is_multiple_use") is not False or row.get("state") != "ACTIVE" or
                row.get("is_authorization") is not False or amount.get("amount_type") != "FIXED" or
                amount.get("total_amount") != payment["cents"] or amount.get("currency") != payment["currency"] or
                set(row.get("allowed_payment_methods", [])) != set(methods)):
            raise ReviewRequired("finix_hosted_checkout_mismatch")
        self.identifier(row["id"])
        self.hosted_url(row["link_url"])
        return row

    def payment_link(self, link):
        return self.request("GET", "/payment_links/" + self.identifier(link))

    def attempts(self, link):
        rows = self.rows("/transfer_attempts", "transfer_attempts", {"entity_id": self.identifier(link)})
        return [row for row in rows if row.get("entity_id") == link and not row.get("is_authorization")]

    def transaction(self, provider_id):
        row = self.request("GET", "/transfers/" + self.identifier(provider_id))
        if row.get("application") != self.application or row.get("id") != provider_id:
            raise ReviewRequired("finix_transfer_mismatch")
        return row

    def method(self, transfer):
        source = self.identifier(transfer["source"])
        instrument = self.request("GET", "/payment_instruments/" + source)
        method = {"PAYMENT_CARD": "card", "BANK_ACCOUNT": "ach"}.get(instrument.get("instrument_type"))
        if not method:
            raise ReviewRequired("finix_payment_method_unknown")
        return method

    def refund(self, transaction, cents, identifier):
        return self.request("POST", f"/transfers/{self.identifier(transaction)}/reversals",
                            payload={"refund_amount": cents, "idempotency_id": identifier})

    def reversals(self, transaction):
        return self.rows(f"/transfers/{self.identifier(transaction)}/reversals", "transfers", {})

    def fees(self, transaction):
        return self.rows("/fees", "fees", {"linked_to": self.identifier(transaction)})
