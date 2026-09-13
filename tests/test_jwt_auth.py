"""JWT security checks independent of the signing library's implementation."""

import base64
import hashlib
import hmac
import json
import time

import pytest

from internal.config.settings import get_settings
from internal.security.auth import AuthError, create_access_token, require_token_payload


def signed_token(payload, *, algorithm="HS256", key=None):
    # Build the RFC 7515 wire format without PyJWT to cover existing HS256 tokens.
    def encode(value):
        raw = json.dumps(value, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=")

    message = encode({"alg": algorithm, "typ": "JWT"}) + b"." + encode(payload)
    secret = key if key is not None else get_settings().secret_key
    signature = hmac.new(secret.encode(), message, hashlib.sha256).digest()
    return (message + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode()


def test_existing_hs256_token_is_accepted():
    payload = {"sub": "admin", "exp": int(time.time()) + 3600, "type": "access"}
    assert require_token_payload(signed_token(payload)) == payload
    assert require_token_payload(create_access_token("admin"))["sub"] == "admin"


@pytest.mark.parametrize("change", [
    {"exp": 1}, {"type": "refresh"}, {"sub": 42}, {"exp": "invalid"},
])
def test_invalid_claims_are_rejected(change):
    payload = {"sub": "admin", "exp": int(time.time()) + 3600, "type": "access"}
    payload.update(change)
    with pytest.raises(AuthError):
        require_token_payload(signed_token(payload))


@pytest.mark.parametrize("missing", ["sub", "exp", "type"])
def test_required_claims_cannot_be_omitted(missing):
    payload = {"sub": "admin", "exp": int(time.time()) + 3600, "type": "access"}
    del payload[missing]
    with pytest.raises(AuthError):
        require_token_payload(signed_token(payload))


def test_wrong_signature_and_algorithm_are_rejected():
    payload = {"sub": "admin", "exp": int(time.time()) + 3600, "type": "access"}
    for token in [signed_token(payload, key="wrong-key"), signed_token(payload, algorithm="none")]:
        with pytest.raises(AuthError):
            require_token_payload(token)
