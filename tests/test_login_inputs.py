"""Offline tests for the bounded sign-in readers and administrator settings."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException, Request
from starlette.types import Message

from ticket_pilot.config import settings
from ticket_pilot.services.login_inputs import (
    PASSKEY_ASSERTION_BYTES,
    PASSKEY_OPTIONS_BYTES,
    PASSWORD_FORM_BYTES,
    read_passkey_login,
    read_passkey_options,
    read_password_login,
    validate_login_settings,
)

FORM = b"application/x-www-form-urlencoded"
JSON = b"application/json"
CSRF = (b"x-csrf-token", b"unit-test-token")


def _request(content_type: bytes, *chunks: bytes, headers: tuple[tuple[bytes, bytes], ...] = ()) -> Request:
    """Provide a session and an ASGI stream with an explicitly controlled length."""

    remaining = iter(enumerate(chunks))

    async def receive() -> Message:
        index, chunk = next(remaining)
        return {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}

    return Request(
        {"type": "http", "headers": [(b"content-type", content_type), *headers], "session": {"csrf_token": CSRF[1].decode()}},
        receive,
    )


def _form(**overrides: str) -> bytes:
    """Serialize the same URL-encoded fields as the login page."""

    return urlencode({"csrf_token": CSRF[1].decode(), "username": "sample", "password": "example", **overrides}).encode()


@pytest.mark.parametrize(
    ("reader", "media_type", "limit"),
    [
        (read_password_login, FORM, PASSWORD_FORM_BYTES),
        (read_passkey_options, JSON, PASSKEY_OPTIONS_BYTES),
        (read_passkey_login, JSON, PASSKEY_ASSERTION_BYTES),
    ],
)
def test_sign_in_readers_bound_declared_and_streamed_bytes(reader: Callable[[Request], Coroutine[Any, Any, object]], media_type: bytes, limit: int) -> None:
    """Reject excessive declarations before reading and enforce caps without trusting the declaration."""

    oversize = (b"content-length", str(limit + 1).encode())
    for request in (
        _request(media_type, headers=(CSRF, oversize)),
        _request(media_type, b" " * limit, b" ", headers=(CSRF,)),
        _request(media_type, b" " * limit, b" ", headers=(CSRF, (b"content-length", b"2"))),
    ):
        with pytest.raises(HTTPException) as error:
            asyncio.run(reader(request))
        assert error.value.status_code == 413


def test_password_form_preserves_characters_and_hides_password_in_repr() -> None:
    """Bound by code points, preserve exact password text and accept the normal checkbox."""

    password = " 🔑+%=&" + "🌐" * 1017 + " "
    assert len(password) == 1024
    body = _form(username="  É" + "a" * 119 + " ", password=password, public_device="1")
    request = _request(FORM + b"; charset=UTF-8", body, headers=((b"content-length", str(len(body)).encode()),))
    login = asyncio.run(read_password_login(request))
    assert login.username == "É" + "a" * 119
    assert login.password == password
    assert login.public_device is True
    assert password not in repr(login)
    assert asyncio.run(read_password_login(_request(FORM, _form()))).public_device is False


@pytest.mark.parametrize(
    ("body", "expected_status"),
    [
        (_form(username=" "), 400),
        (_form(username="u" * 121), 400),
        (_form(username="sample\x00"), 400),
        (_form(password=""), 400),
        (_form(password="x" * 1025), 400),
        (_form(public_device="0"), 400),
        (_form() + b"&username=sample", 400),
        (_form() + b"&unknown=value", 400),
        (_form() + b"%zz", 400),
        (_form() + b"%ff", 400),
        (_form(csrf_token="é"), 403),
        (b"username=sample&password=example", 403),
    ],
)
def test_password_form_rejects_invalid_fields_without_echo(body: bytes, expected_status: int) -> None:
    """Reject malformed, oversized or ambiguous credential fields with a fixed message."""

    with pytest.raises(HTTPException) as error:
        asyncio.run(read_password_login(_request(FORM, body)))
    assert error.value.status_code == expected_status
    assert "example" not in error.value.detail


@pytest.mark.parametrize(
    ("headers", "expected_status"),
    [
        (((b"content-type", FORM),), 415),
        (((b"content-encoding", b"gzip"),), 415),
        (((b"content-length", b"short"),), 400),
        (((b"content-length", b"1"),), 400),
    ],
)
def test_password_form_requires_one_unambiguous_encoding_and_length(headers: tuple[tuple[bytes, bytes], ...], expected_status: int) -> None:
    """Only the login page's uncompressed form format is supported."""

    with pytest.raises(HTTPException) as error:
        asyncio.run(read_password_login(_request(FORM, _form(), headers=headers)))
    assert error.value.status_code == expected_status


def test_device_options_require_csrf_and_an_empty_object() -> None:
    """The browser starts a challenge without passing any identity data."""

    asyncio.run(read_passkey_options(_request(JSON, b"{}", headers=(CSRF,))))
    for headers in ((), (CSRF, CSRF)):
        with pytest.raises(HTTPException) as error:
            asyncio.run(read_passkey_options(_request(JSON, b"{}", headers=headers)))
        assert error.value.status_code == 403

    for body in (b"[]", b"{", b'{"extra":null}', b"\xff"):
        with pytest.raises(HTTPException) as error:
            asyncio.run(read_passkey_options(_request(JSON, body, headers=(CSRF,))))
        assert error.value.status_code == 400


def test_device_login_checks_the_public_key_envelope_before_verification() -> None:
    """Only accept matching IDs, well-formed encoded fields and an actual boolean flag."""

    response = {"clientDataJSON": "YQ", "authenticatorData": "Yg", "signature": "Yw", "userHandle": None}
    assertion = {"id": "aWQ", "rawId": "aWQ", "type": "public-key", "response": response, "public_device": False}
    request = _request(JSON, json.dumps(assertion).encode(), headers=(CSRF,))
    assert asyncio.run(read_passkey_login(request)) == assertion

    duplicate = json.dumps(assertion).replace('"signature": "Yw"', '"signature": "Yw", "signature": "Yw"').encode()
    with pytest.raises(HTTPException) as error:
        asyncio.run(read_passkey_login(_request(JSON, duplicate, headers=(CSRF,))))
    assert error.value.status_code == 400

    for change in (
        {"rawId": "YQ"},
        {"type": "unknown"},
        {"id": "a" * 1028, "rawId": "a" * 1028},
        {"response": []},
        {"response": {**response, "signature": "a"}},
        {"response": {**response, "signature": "Yw=="}},
        {"response": {**response, "userHandle": "YQ" * 50}},
        {"public_device": "false"},
        {"authenticatorAttachment": {}},
    ):
        body = json.dumps({**assertion, **change}).encode()
        with pytest.raises(HTTPException) as error:
            asyncio.run(read_passkey_login(_request(JSON, body, headers=(CSRF,))))
        assert error.value.status_code == 400
        assert "aWQ" not in error.value.detail


def test_admin_credentials_must_fit_the_login_form() -> None:
    """Production password presence is checked separately during application startup."""

    validate_login_settings(replace(settings, app_environment="development", app_password=None))
    validate_login_settings(replace(settings, app_username="Custom Name", app_password="🔑" * 1024))
    for username in ("", " Name", "admin\n", "x" * 121):
        with pytest.raises(RuntimeError, match="APP_USERNAME"):
            validate_login_settings(replace(settings, app_username=username))
    with pytest.raises(RuntimeError, match="APP_PASSWORD") as error:
        validate_login_settings(replace(settings, app_password="z" * 1025))
    assert "zz" not in str(error.value)
