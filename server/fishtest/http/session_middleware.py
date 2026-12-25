"""Persist fishtest sessions with Starlette-compatible middleware.

Wrap Starlette session behavior so fishtest can sign a JSON session payload and
apply a per-request max-age.
"""

from __future__ import annotations

import hashlib
import json
from base64 import b64decode, b64encode
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import TYPE_CHECKING, Literal, cast

import itsdangerous
from itsdangerous.exc import BadSignature
from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection
from valgebra import ValidationError, Validator

from fishtest.http.cookie_session import (
    AUTHENTICATED_AT_KEY,
    DEFAULT_SAMESITE,
    GITHUB_STAMP_KEY,
    HOST_ONLY_SESSION_COOKIE_NAME,
    PASSKEY_STAMP_KEY,
    SESSION_COOKIE_NAME,
    SESSION_STAMP_KEY,
    session_seconds_left,
)
from fishtest.http.settings import SESSION_COOKIE_VALUE_MAX_BYTES

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

# The session is a working dict the views write their own keys into, so its shape
# is the kind rather than a record: a record would reject a key a view is free to
# add and log the user out for it. `load` parses the cookie and checks that much
# in one pass, on a document a browser hands back on every request.
_session_document = Validator(dict[str, object])


def session_signer(secret_key: str) -> itsdangerous.TimestampSigner:
    """Return the signer of the session cookie: HMAC-SHA256 with a key of its own.

    The signer derives the key from the secret with HMAC-SHA256 over the salt.
    """
    return itsdangerous.TimestampSigner(
        secret_key,
        salt="fishtest session cookie",
        key_derivation="hmac",
        digest_method=hashlib.sha256,
    )


class FishtestSessionMiddleware:
    """Session middleware with a per-request max-age.

    On an `https_only` site the cookie is always Secure and has its `__Host-`
    name, and a request that still carries the plain name gets it expired.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        secret_key: str | Callable[[], str],
        max_age: int | None = None,
        same_site: Literal["lax", "strict", "none"] = DEFAULT_SAMESITE,
        https_only: bool = False,
    ) -> None:
        """Initialize the session middleware wrapper."""
        self.app = app
        self._secret_key = secret_key
        self._signer: itsdangerous.TimestampSigner | None = None
        self.session_cookie = (
            HOST_ONLY_SESSION_COOKIE_NAME if https_only else SESSION_COOKIE_NAME
        )
        self.max_age = max_age
        self.same_site = same_site
        self.https_only = https_only

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Load and persist session data for HTTP/WebSocket scopes."""
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        connection = HTTPConnection(scope)
        initial_session_was_empty = True

        session: dict[str, object] = {}
        signer = self._get_signer()
        raw = _cookie_value(scope, self.session_cookie)
        if raw is not None:
            try:
                if self.max_age is None:
                    unsigned = signer.unsign(raw)
                else:
                    unsigned = signer.unsign(raw, max_age=self.max_age)
                session = _session_document.load(b64decode(unsigned))
                initial_session_was_empty = False
            except BadSignature, ValidationError, ValueError, TypeError:
                session = {}

        scope["session"] = session

        async def send_wrapper(message: Message) -> None:
            if message.get("type") == "http.response.start":
                session_data = scope.get("session") or {}
                headers = MutableHeaders(scope=message)
                secure = self.https_only or _is_https_scope(scope)
                force_clear = bool(scope.get("session_force_clear", False))

                if session_data:
                    session_data = _enforce_size_limit(session_data, signer)
                    scope["session"] = session_data
                    max_age = _max_age_from_scope(scope, self.max_age, session_data)
                    data = b64encode(json.dumps(session_data).encode("utf-8"))
                    signed = signer.sign(data)
                    headers.append(
                        "Set-Cookie",
                        _build_cookie_header(
                            name=self.session_cookie,
                            value=signed.decode("utf-8"),
                            max_age=max_age,
                            secure=secure,
                            same_site=self.same_site,
                        ),
                    )
                elif force_clear or not initial_session_was_empty:
                    headers.append(
                        "Set-Cookie",
                        _delete_cookie_header(
                            name=self.session_cookie,
                            secure=secure,
                            same_site=self.same_site,
                        ),
                    )
                if self.https_only and SESSION_COOKIE_NAME in connection.cookies:
                    headers.append(
                        "Set-Cookie",
                        _delete_cookie_header(
                            name=SESSION_COOKIE_NAME,
                            secure=secure,
                            same_site=self.same_site,
                        ),
                    )

            await send(message)

        await self.app(scope, receive, send_wrapper)

    def _get_signer(self) -> itsdangerous.TimestampSigner:
        if self._signer is None:
            if isinstance(self._secret_key, str):
                key = self._secret_key
            else:
                key = self._secret_key()
            self._signer = session_signer(key)
        return self._signer


def _cookie_value(scope: Scope, name: str) -> bytes | None:
    """Return the value of a cookie whose name has exactly these bytes, or None.

    The parser of Starlette strips each Unicode space from a name. A browser takes
    a no-break space before `__Host-` for a part of the name and lets another host
    of the domain set that cookie, which the parser would read as this one.
    """
    value = None
    for header, content in scope["headers"]:
        if header != b"cookie":
            continue
        for pair in content.split(b";"):
            key, _, text = pair.partition(b"=")
            if key.strip(b" \t") == name.encode():
                value = text.strip(b' \t"')
    return value


def _max_age_from_scope(
    scope: Scope,
    fallback: int | None,
    session_data: object,
) -> int | None:
    if "session_max_age" not in scope:
        return _max_age_from_session_data(session_data, fallback)
    value = scope.get("session_max_age", fallback)
    if value is None:
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return fallback


def _max_age_from_session_data(
    session_data: object,
    fallback: int | None,
) -> int | None:
    if not isinstance(session_data, dict):
        return fallback
    typed_session_data = cast("dict[str, object]", session_data)
    value = typed_session_data.get("remember_max_age")
    if isinstance(value, int) and value >= 0:
        # The browser drops the cookie when the server ends the login.
        return session_seconds_left(typed_session_data)
    return fallback


def _is_https_scope(scope: Scope) -> bool:
    headers = dict(scope.get("headers") or [])
    forwarded = headers.get(b"x-forwarded-proto", b"").split(b",", 1)[0].strip()
    if forwarded:
        return forwarded == b"https"
    return scope.get("scheme") == "https"


def _build_cookie_header(
    *,
    name: str,
    value: str,
    max_age: int | None,
    secure: bool,
    same_site: str,
) -> str:
    flags = ["httponly", f"samesite={same_site}"]
    if secure:
        flags.append("secure")
    age_parts: list[str] = []
    if max_age is not None:
        expires_at = datetime.now(UTC) + timedelta(seconds=max_age)
        expires = format_datetime(expires_at, usegmt=True)
        age_parts.append(f"Max-Age={max_age}")
        age_parts.append(f"Expires={expires}")
    attrs = [f"{name}={value}", "path=/", *age_parts, *flags]
    return "; ".join(attrs)


def _delete_cookie_header(
    *,
    name: str,
    secure: bool,
    same_site: str,
) -> str:
    flags = ["httponly", f"samesite={same_site}"]
    if secure:
        flags.append("secure")
    attrs = [
        f"{name}=null",
        "path=/",
        "Max-Age=0",
        "Expires=Thu, 01 Jan 1970 00:00:00 GMT",
        *flags,
    ]
    return "; ".join(attrs)


def _cookie_size_ok(value: str) -> bool:
    return len(value.encode("utf-8")) <= SESSION_COOKIE_VALUE_MAX_BYTES


def _encode_cookie_value(
    payload: dict[str, object],
    signer: itsdangerous.TimestampSigner,
) -> str:
    data = b64encode(json.dumps(payload).encode("utf-8"))
    signed = signer.sign(data)
    return signed.decode("utf-8")


def _shrink_flashes(payload: dict[str, object]) -> None:
    flashes = payload.get("flashes")
    if not isinstance(flashes, dict):
        return

    typed_flashes = cast("dict[str, object]", flashes)
    queues: list[tuple[str, list[object]]] = []
    for key, bucket in typed_flashes.items():
        if isinstance(bucket, list) and bucket:
            queues.append((str(key), cast("list[object]", bucket)))

    while queues:
        key, bucket = queues.pop(0)
        if bucket:
            bucket.pop(0)
        if bucket:
            queues.append((key, bucket))
        else:
            typed_flashes.pop(key, None)
        if not typed_flashes:
            payload.pop("flashes", None)
            break


def _enforce_size_limit(
    payload: dict[str, object],
    signer: itsdangerous.TimestampSigner,
) -> dict[str, object]:
    candidate = dict(payload)
    value = _encode_cookie_value(candidate, signer)
    if _cookie_size_ok(value):
        return candidate

    _shrink_flashes(candidate)
    value = _encode_cookie_value(candidate, signer)
    if _cookie_size_ok(value):
        return candidate

    candidate.pop("flashes", None)
    value = _encode_cookie_value(candidate, signer)
    if _cookie_size_ok(value):
        return candidate

    minimal: dict[str, object] = {}
    for key in (
        "user",
        SESSION_STAMP_KEY,
        AUTHENTICATED_AT_KEY,
        # Without them another session would pass as one of the password.
        GITHUB_STAMP_KEY,
        PASSKEY_STAMP_KEY,
        "csrf_token",
        "created_at",
        "updated_at",
        "remember_max_age",
    ):
        if key in candidate:
            minimal[key] = candidate[key]
    return minimal
