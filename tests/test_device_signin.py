"""Exercise Device sign-in with a test-only authenticator and the real WebAuthn verifier."""

from __future__ import annotations

import hashlib
import json
import secrets

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import select
from webauthn.helpers import bytes_to_base64url, encode_cbor
from webauthn.helpers.cose import COSECRV, COSEKTY, COSEAlgorithmIdentifier, COSEKey

from tests.conftest import extract_csrf_token
from ticket_pilot import database
from ticket_pilot.models import LoginAttempt, WebAuthnCredential, WebUser


def _store_test_passkey(private_key: ec.EllipticCurvePrivateKey) -> tuple[str, str]:
    """Seed the managed user's public credential in the same format as WebAuthn registration."""

    numbers = private_key.public_key().public_numbers()
    public_key = encode_cbor(
        {
            COSEKey.KTY: COSEKTY.EC2,
            COSEKey.ALG: COSEAlgorithmIdentifier.ECDSA_SHA_256,
            COSEKey.CRV: COSECRV.P256,
            COSEKey.X: numbers.x.to_bytes(32, "big"),
            COSEKey.Y: numbers.y.to_bytes(32, "big"),
        }
    )
    credential_id = bytes_to_base64url(secrets.token_bytes(32))
    with database.SessionLocal() as session:
        user_id = session.scalars(select(WebUser.id).where(WebUser.username == "tech")).one()
        session.add(
            WebAuthnCredential(
                web_user_id=user_id,
                credential_id=credential_id,
                credential_public_key=bytes_to_base64url(public_key),
                sign_count=1,
            )
        )
        session.commit()
    return user_id, credential_id


@pytest.mark.parametrize("outcome", ["verified", "missing_user_verification", "wrong_key", "disabled", "disabled_wrong_key"])
def test_device_signin_with_signed_assertion(client: TestClient, outcome: str) -> None:
    """Only a verified, correctly signed assertion may create a session and advance the counter."""

    private_key = ec.generate_private_key(ec.SECP256R1())
    user_id, credential_id = _store_test_passkey(private_key)
    if outcome.startswith("disabled"):
        with database.SessionLocal() as session:
            session.get(WebUser, user_id).disabled = True
            session.commit()
    headers = {"X-CSRF-Token": extract_csrf_token(client.get("/login").text)}
    options = client.post("/login/passkey/options", headers=headers, json={})
    assert options.status_code == 200
    public_key = options.json()["publicKey"]
    assert public_key["userVerification"] == "required"
    assert public_key["rpId"] == "testserver"

    client_data = json.dumps(
        {
            "type": "webauthn.get",
            "challenge": public_key["challenge"],
            "origin": "http://testserver",
        }
    ).encode()
    # WebAuthn signs the RP ID hash, presence/verification flags, four-byte
    # signature counter and client data hash. Only the public key is persisted.
    flags = 0x01 if outcome == "missing_user_verification" else 0x05
    authenticator_data = hashlib.sha256(b"testserver").digest() + bytes([flags]) + (2).to_bytes(4, "big")
    signing_key = ec.generate_private_key(ec.SECP256R1()) if outcome.endswith("wrong_key") else private_key
    signature = signing_key.sign(authenticator_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
    result = client.post(
        "/login/passkey/verify",
        headers=headers,
        json={
            "type": "public-key",
            "id": credential_id,
            "rawId": credential_id,
            "authenticatorAttachment": "platform",
            "public_device": False,
            "response": {
                "clientDataJSON": bytes_to_base64url(client_data),
                "authenticatorData": bytes_to_base64url(authenticator_data),
                "signature": bytes_to_base64url(signature),
                "userHandle": bytes_to_base64url(user_id.encode()),
            },
        },
    )

    config = client.get("/config", follow_redirects=False)
    with database.SessionLocal() as session:
        credential = session.scalars(select(WebAuthnCredential)).one()
        attempt = session.scalars(select(LoginAttempt)).one()
        if outcome == "verified":
            assert result.status_code == 200
            assert result.json()["authenticated"] is True
            assert config.status_code == 200
            assert "Test Technician (tech)" in config.text
            assert attempt.succeeded and attempt.web_user_id == user_id
            assert attempt.authentication_method == "passkey"
            assert credential.sign_count == 2
            assert credential.last_used_at_utc is not None
        else:
            assert result.status_code == 400
            assert result.json()["fallback"] == "password"
            assert ("disabled" in result.json()["detail"]) == (outcome == "disabled")
            assert config.status_code == 303
            assert config.headers["location"] == "/login"
            assert not attempt.succeeded
            assert credential.sign_count == 1
            assert credential.last_used_at_utc is None
