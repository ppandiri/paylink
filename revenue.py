"""Versioned merchant pricing and integer-based financial estimates."""
from decimal import Decimal, ROUND_HALF_UP

import simplejson

from integrations import ReviewRequired
from storage import audit, now


STRATEGIES = {"interchange_plus", "interchange_dues", "blended"}
ASSUMPTIONS = {
    "interchange_bps", "network_bps", "processor_bps", "processor_fixed", "ach_processor_bps",
    "ach_processor_fixed", "ach_processor_cap", "monthly_account", "onboarding", "refund_cost",
    "dispute_cost", "international_bps", "international_fixed", "other_monthly", "contract_share_bps",
}


def fraction(amount, basis_points):
    return int((Decimal(amount) * basis_points / 10000).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def estimate(price, amount, method, international=False):
    assumptions = simplejson.loads(price["costs"])
    get = assumptions.get
    if method == "ach":
        variable = fraction(amount, get("ach_processor_bps", 0))
        variable = min(variable, get("ach_processor_cap", variable))
        fee = fraction(amount, price["ach_bps"]) + price["ach_fixed"]
        cost = variable + get("ach_processor_fixed", 0)
    else:
        interchange = fraction(amount, get("interchange_bps", 0))
        network = fraction(amount, get("network_bps", 0))
        fee = fraction(amount, price["card_bps"]) + price["card_fixed"]
        if price["strategy"] in {"interchange_plus", "interchange_dues"}:
            fee += interchange
        if price["strategy"] == "interchange_dues":
            fee += network
        cost = interchange + network + fraction(amount, get("processor_bps", 0)) + get("processor_fixed", 0)
        if international:
            cost += fraction(amount, get("international_bps", 0)) + get("international_fixed", 0)
    gross = fee - cost
    residual = fraction(gross, get("contract_share_bps", 10000)) if gross > 0 else gross
    return fee, cost, residual


def monthly(price, volume, count, existing_bps, existing_fixed, existing_monthly=0):
    if volume <= 0 or count <= 0:
        raise ValueError("Volume and transaction count must be positive")
    average, remainder = divmod(volume, count)
    per_payment = estimate(price, average, "card")
    high = estimate(price, average + 1, "card")
    fee, cost, residual = (low * (count - remainder) + upper * remainder
                           for low, upper in zip(per_payment, high))
    old = fraction(volume, existing_bps) + count * existing_fixed + existing_monthly
    assumptions = simplejson.loads(price["costs"])
    overhead = assumptions.get("monthly_account", 0) + assumptions.get("other_monthly", 0)
    return {"current": old, "proposed": fee, "cost": cost, "savings": old - fee,
            "annual": (old - fee) * 12, "gross_residual": fee - cost,
            "profitability": residual - overhead, "average": average}


def latest(conn, merchant):
    return conn.execute("SELECT * FROM pricing WHERE merchant=? ORDER BY created DESC,id DESC LIMIT 1",
                        (merchant,)).fetchone()


def effective(conn, merchant):
    return conn.execute("SELECT * FROM pricing WHERE merchant=? AND effective IS NOT NULL "
                        "ORDER BY effective DESC,created DESC,id DESC LIMIT 1", (merchant,)).fetchone()


def apply_price(conn, merchant, client):
    price = latest(conn, merchant)
    processor = conn.execute("SELECT * FROM processors WHERE merchant=?", (merchant,)).fetchone()
    if not price or not price["accepted"] or price["effective"] is not None:
        return
    if not processor or processor["status"] != "APPROVED":
        return
    if conn.execute("SELECT 1 FROM checkout_sessions WHERE merchant=? AND status IN ('active','review')",
                    (merchant,)).fetchone():
        return
    remote = client.merchant(processor["provider_merchant"])
    if client.status(remote) != "APPROVED" or remote.get("merchant_profile") != processor["profile_id"]:
        raise ReviewRequired("finix_merchant_pricing_mismatch")
    profile = price["fee_profile"]
    if not profile:
        # Commit the created resource before attempting assignment in a later job.
        profile = client.create_fee_profile(price)
        conn.execute("UPDATE pricing SET fee_profile=? WHERE id=?", (profile, price["id"]))
        return
    client.assign_fee_profile(processor["profile_id"], profile)
    conn.execute("UPDATE pricing SET effective=? WHERE id=?", (now(), price["id"]))
    audit(conn, merchant, "pricing_effective", price["id"])
