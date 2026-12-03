"""Shared authentication, signature and input primitives."""
import base64
import hashlib
import hmac
import re
import secrets
from email.headerregistry import Address

import simplejson
from flask import current_app

from storage import now


def dump(data):
    return simplejson.dumps(data, separators=(",", ":"), sort_keys=True)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def encrypt(data):
    return current_app.config["CRYPTO"].encrypt(dump(data).encode()).decode()


def decrypt(value):
    return simplejson.loads(current_app.config["CRYPTO"].decrypt(value.encode()))


def keyed(value):
    return hmac.new(current_app.secret_key.encode(), value.encode(), "sha256").hexdigest()


def signature(secret, raw):
    return base64.b64encode(hmac.digest(secret, raw, "sha256")).decode()


def finix_signature(header, raw, verifier):
    fields = [item.strip().split("=", 1) for item in header.split(",") if "=" in item]
    times = [value for name, value in fields if name == "timestamp"]
    if not verifier or len(times) != 1 or not re.fullmatch(r"[0-9]{1,12}", times[0]):
        return False
    if abs(now() - int(times[0])) > 300:
        return False
    expected = hmac.new(verifier.encode(), times[0].encode() + b":" + raw, "sha256").hexdigest()
    return any(hmac.compare_digest(expected.encode(), value.lower().encode())
               for name, value in fields if name == "sig")


def new_key():
    return secrets.token_urlsafe(24)


def valid_email(value):
    if not isinstance(value, str) or not 3 <= len(value) <= 254 or not value.isascii():
        return False
    try:
        address = Address(addr_spec=value)
    except (ValueError, IndexError):
        return False
    return address.addr_spec == value and "." in address.domain and bool(address.username)
