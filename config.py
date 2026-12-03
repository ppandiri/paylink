"""Runtime configuration shared by the web service and workers."""
import os
import secrets
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.fernet import Fernet


def configure(app, overrides):
    names = """
        DATABASE_URL SECRET_KEY INTEGRATION_ENCRYPTION_KEY PUBLIC_BASE_URL PAYLINK_MODE
        FINIX_ENVIRONMENT FINIX_API_USERNAME FINIX_API_PASSWORD FINIX_APPLICATION_ID
        FINIX_PROCESSOR FINIX_MAX_TRANSACTION_MINOR FINIX_WEBHOOK_SIGNING_KEY CHECKOUT_TERMS_URL
        QBO_CLIENT_ID QBO_CLIENT_SECRET QBO_REDIRECT_URI QBO_ENVIRONMENT QBO_WEBHOOK_VERIFIER
        SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASSWORD EMAIL_FROM EMAIL_TEST_TO ADMIN_TOKEN OUTBOUND_WEBHOOK_HOSTS
        LIVE_PAYMENTS_ENABLED SUPPORT_EMAIL FINIX_SANDBOX_TEST_MERCHANT
    """.split()
    app.config.from_mapping({name: os.getenv(name) for name in names})
    app.config.update(DATABASE=os.getenv("DATABASE", "paylink.db"), MAX_CONTENT_LENGTH=256 * 1024)
    app.config.update(overrides or {})
    cfg = app.config
    cfg["PAYLINK_MODE"] = mode = cfg["PAYLINK_MODE"] or "demo"
    if mode not in {"demo", "sandbox", "production"}:
        raise RuntimeError("Invalid PAYLINK_MODE")
    cfg["QBO_ENVIRONMENT"] = cfg["QBO_ENVIRONMENT"] or "sandbox"
    if cfg["QBO_ENVIRONMENT"] != ("production" if mode == "production" else "sandbox"):
        raise RuntimeError("QBO_ENVIRONMENT must match PAYLINK_MODE")
    cfg["LIVE_PAYMENTS_ENABLED"] = str(cfg["LIVE_PAYMENTS_ENABLED"]).lower() in {"1", "true"}
    if cfg["LIVE_PAYMENTS_ENABLED"] and mode != "production":
        raise RuntimeError("Live processing requires production mode")
    sandbox_merchant = cfg["FINIX_SANDBOX_TEST_MERCHANT"]
    if sandbox_merchant:
        if mode != "sandbox":
            raise RuntimeError("FINIX_SANDBOX_TEST_MERCHANT is only available in sandbox mode")
        try:
            cfg["FINIX_SANDBOX_TEST_MERCHANT"] = str(UUID(sandbox_merchant))
        except (AttributeError, TypeError, ValueError):
            raise RuntimeError("FINIX_SANDBOX_TEST_MERCHANT must be a Magnus merchant ID") from None
    hosted = any(os.getenv(name) for name in ("K_SERVICE", "CLOUD_RUN_JOB", "RENDER"))
    required = set()
    if hosted or mode != "demo":
        required.update({"DATABASE_URL", "SECRET_KEY", "INTEGRATION_ENCRYPTION_KEY", "PUBLIC_BASE_URL"})
    if mode == "production":
        required.update({"ADMIN_TOKEN", "SUPPORT_EMAIL"})
    if cfg["LIVE_PAYMENTS_ENABLED"]:
        required.update({"FINIX_API_USERNAME", "FINIX_API_PASSWORD", "FINIX_APPLICATION_ID",
                         "FINIX_WEBHOOK_SIGNING_KEY", "CHECKOUT_TERMS_URL", "FINIX_MAX_TRANSACTION_MINOR"})
    cfg["FINIX_ENVIRONMENT"] = cfg["FINIX_ENVIRONMENT"] or ("live" if mode == "production" else "sandbox")
    if cfg["FINIX_ENVIRONMENT"] != ("live" if mode == "production" else "sandbox"):
        raise RuntimeError("FINIX_ENVIRONMENT must match PAYLINK_MODE")
    finix = ("FINIX_API_USERNAME", "FINIX_API_PASSWORD", "FINIX_APPLICATION_ID")
    if any(cfg[key] for key in finix) and not all(cfg[key] for key in finix):
        raise RuntimeError("Configure all Finix API credentials and the application ID together")
    if mode == "demo" and any(cfg[key] for key in finix):
        raise RuntimeError("Finix credentials are disabled in demo mode")
    if missing := sorted(name for name in required if not cfg[name]):
        raise RuntimeError("Missing configuration: " + ", ".join(missing))
    try:
        limit = int(cfg["FINIX_MAX_TRANSACTION_MINOR"] or "100000")
        if not 1 <= limit <= 999999999:
            raise ValueError
    except (TypeError, ValueError):
        raise RuntimeError("FINIX_MAX_TRANSACTION_MINOR must be a positive amount in minor units") from None
    cfg["FINIX_MAX_TRANSACTION_MINOR"] = limit
    base = urlsplit(cfg["PUBLIC_BASE_URL"] or "http://127.0.0.1:8000")
    if not base.hostname or base.username or base.query or base.fragment or base.path.rstrip("/"):
        raise RuntimeError("PUBLIC_BASE_URL must be an origin")
    if ((hosted or mode == "production") and base.scheme != "https") or base.scheme not in {"http","https"}:
        raise RuntimeError("Invalid PUBLIC_BASE_URL scheme")
    cfg["PUBLIC_BASE_URL"] = f"{base.scheme}://{base.netloc}"
    cfg["SESSION_COOKIE_SECURE"] = base.scheme == "https"
    cfg["TRUST_HOSTING_PROXY"] = hosted
    cfg["SESSION_COOKIE_HTTPONLY"] = True
    cfg["SESSION_COOKIE_SAMESITE"] = "Lax"
    cfg["PERMANENT_SESSION_LIFETIME"] = 3600
    cfg["SECRET_KEY"] = cfg["SECRET_KEY"] or secrets.token_hex(32)
    cfg["CRYPTO"] = Fernet(cfg["INTEGRATION_ENCRYPTION_KEY"] or Fernet.generate_key())
