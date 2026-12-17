"""Bound and validate public sign-in requests before any credential lookup."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, TypeGuard
from urllib.parse import parse_qsl

from fastapi import HTTPException, Request, status
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url

from ticket_pilot.config import Settings
from ticket_pilot.security import validate_csrf_token
from ticket_pilot.services.users import MAX_PASSWORD_LENGTH, MAX_USERNAME_LENGTH

# Even a fully percent-encoded UTF-8 form with four-byte characters fits here.
PASSWORD_FORM_BYTES = 16 * 1024
PASSKEY_OPTIONS_BYTES = 1024
PASSKEY_ASSERTION_BYTES = 32 * 1024
# WebAuthnCredential.credential_id is a base64url string. A 64-byte WebAuthn
# user handle needs at most 86 characters without padding.
_CREDENTIAL_ID_CHARS = 1024
_USER_HANDLE_CHARS = 86
_FORM_FIELDS = {"username", "password", "public_device", "csrf_token"}
_UNESCAPED_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")


@dataclass(frozen=True)
class PasswordLogin:
    """Validated form fields. Keep the submitted password out of representations."""

    username: str
    password: str = field(repr=False)
    public_device: bool


def _valid_username(username: str) -> bool:
    """Accept printable names uniformly, including configured administrator names."""

    return 0 < len(username) <= MAX_USERNAME_LENGTH and username.isprintable()


def validate_login_settings(application_settings: Settings) -> None:
    """Reject unreachable administrator credentials without revealing their values."""

    username = application_settings.app_username
    if not _valid_username(username) or username != username.strip():
        raise RuntimeError(f"APP_USERNAME must be 1–{MAX_USERNAME_LENGTH} printable characters without surrounding spaces.")
    password = application_settings.app_password
    # Existing startup checks separately require a non-default password in production.
    if password is not None and not 0 < len(password) <= MAX_PASSWORD_LENGTH:
        raise RuntimeError(f"APP_PASSWORD must be 1–{MAX_PASSWORD_LENGTH} characters.")


def _invalid_request() -> HTTPException:
    """Use fixed errors so parser diagnostics never echo credentials."""

    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid sign-in request.")


async def _read_body(request: Request, media_type: str, limit: int) -> bytes:
    """Check declared length early and enforce the same cap on streamed bytes."""

    headers = request.headers
    content_type = headers.get("content-type", "").lower().strip()
    if (
        len(headers.getlist("content-type")) != 1
        or not re.fullmatch(rf'{re.escape(media_type)}(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?', content_type)
        or headers.getlist("content-encoding") not in ([], ["identity"])
    ):
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail="Unsupported sign-in format.")

    lengths = headers.getlist("content-length")
    if lengths and (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0])):
        raise _invalid_request()
    declared = int(lengths[0]) if lengths else None
    if declared is not None and declared > limit:
        raise HTTPException(status_code=413, detail="Sign-in request too large.")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(status_code=413, detail="Sign-in request too large.")
        body.extend(chunk)
    if declared is not None and declared != len(body):
        raise _invalid_request()
    return bytes(body)


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate names, including inside nested JSON objects."""

    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise _invalid_request()
    return fields


async def read_password_login(request: Request) -> PasswordLogin:
    """Parse the browser form once, preserving the password exactly as submitted."""

    body = await _read_body(request, "application/x-www-form-urlencoded", PASSWORD_FORM_BYTES)
    try:
        encoded = body.decode("utf-8")
        if _UNESCAPED_PERCENT.search(encoded):
            raise _invalid_request()
        pairs = parse_qsl(encoded, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=len(_FORM_FIELDS))
        fields = _unique_fields(pairs)
    except ValueError:
        raise _invalid_request() from None

    token = fields.get("csrf_token", "")
    validate_csrf_token(request, token if token.isascii() else None)
    # Trim surrounding spaces on the username alone. Never truncate a credential.
    username = fields.get("username", "").strip(" ")
    password = fields.get("password", "")
    if fields.keys() - _FORM_FIELDS or ("public_device" in fields and fields["public_device"] != "1"):
        raise _invalid_request()
    if not _valid_username(username) or not 0 < len(password) <= MAX_PASSWORD_LENGTH:
        raise _invalid_request()
    return PasswordLogin(username, password, "public_device" in fields)


async def _read_passkey_json(request: Request, limit: int) -> dict[str, Any]:
    """Require a single CSRF header and one UTF-8 JSON object."""

    tokens = request.headers.getlist("x-csrf-token")
    validate_csrf_token(request, tokens[0] if len(tokens) == 1 and tokens[0].isascii() else None)
    body = await _read_body(request, "application/json", limit)
    try:
        fields = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise _invalid_request() from None
    if not isinstance(fields, dict):
        raise _invalid_request()
    return fields


async def read_passkey_options(request: Request) -> None:
    """The browser requests a challenge with an empty JSON object."""

    if await _read_passkey_json(request, PASSKEY_OPTIONS_BYTES):
        raise _invalid_request()


def _is_base64url(value: object) -> TypeGuard[str]:
    """Require canonical unpadded encoding even if the decoder tolerates extra characters."""

    if not isinstance(value, str) or not value:
        return False
    try:
        return bytes_to_base64url(base64url_to_bytes(value)) == value
    except ValueError:
        return False


async def read_passkey_login(request: Request) -> dict[str, Any]:
    """Check the assertion envelope. WebAuthn still verifies the signed contents."""

    fields = await _read_passkey_json(request, PASSKEY_ASSERTION_BYTES)
    credential_id = fields.get("id")
    response = fields.get("response")
    if (
        fields.keys() - {"id", "rawId", "type", "authenticatorAttachment", "response", "public_device"}
        or not _is_base64url(credential_id)
        or len(credential_id) > _CREDENTIAL_ID_CHARS
        or credential_id != fields.get("rawId")
        or fields.get("type") != "public-key"
        or fields.get("authenticatorAttachment") not in (None, "cross-platform", "platform")
        or not isinstance(fields.get("public_device", False), bool)
        or not isinstance(response, dict)
    ):
        raise _invalid_request()

    # Only pass assertion fields to the verifier. Registration metadata is unused.
    required = ("clientDataJSON", "authenticatorData", "signature")
    user_handle = response.get("userHandle")
    if (
        response.keys() - {*required, "userHandle", "attestationObject", "transports"}
        or not all(_is_base64url(response.get(name)) for name in required)
        or (user_handle is not None and (not _is_base64url(user_handle) or len(user_handle) > _USER_HANDLE_CHARS))
    ):
        raise _invalid_request()
    response.pop("attestationObject", None)
    response.pop("transports", None)
    return fields
