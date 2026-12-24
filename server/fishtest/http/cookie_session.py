"""Provide cookie-backed session helpers for the FastAPI UI.

Keep the legacy ``CookieSession`` surface while delegating persistence to
Starlette session middleware backed by ``request.scope["session"]``.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal

from fishtest.http.settings import (
    AUTHENTICATION_SECRET,
    GITHUB_NOTICE_DAYS,
    SESSION_MAX_AGE_SECONDS,
    SESSION_REMEMBER_ME_MAX_AGE_SECONDS,
    secret_value,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from starlette.requests import Request

_EPOCH: Final = datetime.fromtimestamp(0, UTC)

SESSION_COOKIE_NAME: Final[str] = "fishtest_session"
# The name on a site served over HTTPS. A browser takes a `__Host-` cookie only
# with Secure, the path / and no domain, so no other host can set or read it.
HOST_ONLY_SESSION_COOKIE_NAME: Final[str] = f"__Host-{SESSION_COOKIE_NAME}"
SESSION_STAMP_KEY: Final[str] = "password_stamp"
AUTHENTICATED_AT_KEY: Final[str] = "authenticated_at"
GITHUB_STAMP_KEY: Final[str] = "github_stamp"
GITHUB_NOTICES_SEEN_KEY: Final[str] = "github_notices_seen"
DEFAULT_SAMESITE: Final[Literal["lax", "strict", "none"]] = "lax"
INSECURE_DEV_ENV: Final[str] = "FISHTEST_INSECURE_DEV"
# The shortest cookie signing secret outside development mode.
# Details: docs/deployment.md (section: "Secrets").
AUTHENTICATION_SECRET_MIN_LENGTH: Final[int] = 32


class MissingAuthenticationSecretError(RuntimeError):
    """Raised outside insecure mode for a missing or short authentication secret."""

    def __init__(self, env_name: str) -> None:
        """Create a MissingAuthenticationSecretError for the given env var name."""
        message = (
            f"The {AUTHENTICATION_SECRET.credential} credential and "
            f"{AUTHENTICATION_SECRET.variable} hold no secret of "
            f"{AUTHENTICATION_SECRET_MIN_LENGTH} characters or more (generate one "
            f"with: openssl rand -hex 32; or set {env_name}=1 to allow insecure "
            "dev fallback)."
        )
        super().__init__(message)


def _secret_key() -> str:
    """Return the application secret used for cookie signing.

    Development mode also takes a short secret, and replaces a missing one with
    the insecure fallback.
    """
    value = secret_value(AUTHENTICATION_SECRET)
    if len(value) >= AUTHENTICATION_SECRET_MIN_LENGTH:
        return value
    insecure = os.environ.get(INSECURE_DEV_ENV, "").strip().lower()
    if insecure in {"1", "true", "yes", "on"}:
        return value or "insecure-dev-secret"
    raise MissingAuthenticationSecretError(INSECURE_DEV_ENV)


def session_secret_key() -> str:
    """Expose the session signing key for middleware configuration."""
    return _secret_key()


def _derived_key(purpose: str) -> bytes:
    """Return the key of one purpose, so no key serves two.

    One block of HKDF-Expand with SHA-256 (RFC 5869, section 2.3), keyed with the
    secret itself, which is random (section 3.3).
    Details: docs/deployment.md (section: "Secrets").
    """
    return hmac.digest(_secret_key().encode(), f"{purpose}\x01".encode(), "sha256")


def password_stamp(username: str, password: str) -> str:
    """Return a value that changes with the password and does not reveal it.

    The session cookie is signed, not encrypted, so it carries this and not the
    password. Details: docs/ui-reference.md (section: "Session validity").
    """
    message = f"{username}\0{password}".encode()
    key = _derived_key("fishtest password stamp")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def session_matches_password(
    session_data: Mapping[str, object],
    username: str,
    password: str,
) -> bool:
    """Return whether a session was stamped with this user's current password."""
    stamp = session_data.get(SESSION_STAMP_KEY)
    if not isinstance(stamp, str):
        return False
    return hmac.compare_digest(
        stamp.encode(),
        password_stamp(username, password).encode(),
    )


def github_stamp(link_id: str, client_secret: str) -> str:
    """Return a value that changes with a GitHub link and with the client secret.

    `link_id` is new for each link, so a session of a removed link does not come
    back with the next one, and a new client secret ends every GitHub session.
    """
    message = f"{link_id}\0{client_secret}".encode()
    key = _derived_key("fishtest GitHub stamp")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def session_matches_github_link(
    session_data: Mapping[str, object],
    link_id: str,
    client_secret: str,
) -> bool:
    """Return whether a GitHub login made the session under this link and secret."""
    stamp = session_data.get(GITHUB_STAMP_KEY)
    if not isinstance(stamp, str):
        return False
    return hmac.compare_digest(
        stamp.encode(),
        github_stamp(link_id, client_secret).encode(),
    )


def _login_time(session_data: Mapping[str, object]) -> int | None:
    """Return when the session's user logged in, as an epoch time.

    A session that does not say is measured from its creation, which comes
    before its login.
    """
    login_time = session_data.get(AUTHENTICATED_AT_KEY)
    if isinstance(login_time, int):
        return login_time
    created_at = session_data.get("created_at")
    if not isinstance(created_at, str):
        return None
    try:
        return int(datetime.fromisoformat(created_at).timestamp())
    except ValueError:
        return None


def github_notices_since(session_data: Mapping[str, object]) -> datetime:
    """Return the time after which the session has GitHub notices to show.

    The newest one it dismissed, or `GITHUB_NOTICE_DAYS` before its login, so a
    user who logs in again learns of a change made while away.
    """
    seen = session_data.get(GITHUB_NOTICES_SEEN_KEY)
    if isinstance(seen, int):
        return _EPOCH + timedelta(milliseconds=seen)
    login_time = _login_time(session_data) or 0
    return _EPOCH + timedelta(seconds=login_time, days=-GITHUB_NOTICE_DAYS)


def dismiss_github_notices(session_data: dict[str, object], newest: str) -> None:
    """Hide from the session the notices up to the `newest` its page showed.

    `newest` is the time of that notice in milliseconds, as a form sends it. A
    later notice, which the page did not show, stays.
    """
    if newest.isascii() and newest.isdigit():
        now = time.time_ns() // 1_000_000
        session_data[GITHUB_NOTICES_SEEN_KEY] = min(int(newest[:16]), now)


def epoch_milliseconds(moment: datetime) -> int:
    """Return a time as MongoDB stores it, without the rounding of a float."""
    return (moment - _EPOCH) // timedelta(milliseconds=1)


def session_seconds_left(session_data: Mapping[str, object]) -> int:
    """Return the seconds until the session's login ends, or 0 once it has.

    The settings hold the lifetimes and not the cookie, so a shorter setting
    ends the sessions that exist too.
    """
    login_time = _login_time(session_data)
    if login_time is None:
        return 0
    lifetime = SESSION_MAX_AGE_SECONDS
    remembered = session_data.get("remember_max_age")
    if isinstance(remembered, int):
        lifetime = min(remembered, SESSION_REMEMBER_ME_MAX_AGE_SECONDS)
    return max(0, login_time + lifetime - int(time.time()))


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class CookieSession:
    """Dict-backed session with CSRF + flash helpers."""

    data: dict[str, Any]

    def get_csrf_token(self) -> str:
        """Return the CSRF token, generating one if needed."""
        token = self.data.get("csrf_token")
        if isinstance(token, str) and token:
            return token
        token = secrets.token_hex(32)
        self.data["csrf_token"] = token
        return token

    def new_csrf_token(self) -> str:
        """Rotate the CSRF token."""
        token = secrets.token_hex(32)
        self.data["csrf_token"] = token
        return token

    def flash(self, message: str, queue: str | None = None) -> None:
        """Add a flash message to the given queue."""
        key = queue or ""
        flashes = self.data.setdefault("flashes", {})
        if not isinstance(flashes, dict):
            flashes = {}
            self.data["flashes"] = flashes
        bucket = flashes.setdefault(key, [])
        if not isinstance(bucket, list):
            bucket = []
            flashes[key] = bucket
        bucket.append(str(message))

    def peek_flash(self, queue: str | None = None) -> bool:
        """Return whether there are queued flashes (without consuming them)."""
        key = queue or ""
        flashes = self.data.get("flashes")
        if not isinstance(flashes, dict):
            return False
        bucket = flashes.get(key)
        return isinstance(bucket, list) and len(bucket) > 0

    def pop_flash(self, queue: str | None = None) -> list[str]:
        """Consume and return flash messages for the given queue."""
        key = queue or ""
        flashes = self.data.get("flashes")
        if not isinstance(flashes, dict):
            return []
        bucket = flashes.pop(key, [])
        if not isinstance(bucket, list):
            bucket = []
        if not flashes:
            self.data.pop("flashes", None)
        return [str(x) for x in bucket]

    def invalidate(self) -> None:
        """Clear all session data."""
        self.data.clear()


def load_session(request: Request) -> CookieSession:
    """Return a `CookieSession` backed by `request.scope["session"]`."""
    scope = request.scope
    session = scope.get("session")
    if not isinstance(session, dict):
        session = {}
        scope["session"] = session
    session.setdefault("created_at", _utc_now_iso())
    return CookieSession(data=session)


def authenticated_user(session: CookieSession) -> str | None:
    """Return the logged-in username from the session, if present."""
    value = session.data.get("user")
    return value if isinstance(value, str) and value else None


def authenticated_user_from_data(session_data: Mapping[str, object]) -> str | None:
    """Return the logged-in username from raw session data, if present."""
    value = session_data.get("user")
    return value if isinstance(value, str) and value else None


def mark_session_max_age(request: Request, max_age: int | None) -> None:
    """Override the cookie max-age for the current request."""
    if max_age is None:
        return
    request.scope["session_max_age"] = max_age


def mark_session_force_clear(request: Request) -> None:
    """Force the response to emit an expired session cookie."""
    request.scope["session_force_clear"] = True


__all__ = [
    "AUTHENTICATED_AT_KEY",
    "AUTHENTICATION_SECRET_MIN_LENGTH",
    "DEFAULT_SAMESITE",
    "GITHUB_STAMP_KEY",
    "HOST_ONLY_SESSION_COOKIE_NAME",
    "INSECURE_DEV_ENV",
    "SESSION_COOKIE_NAME",
    "SESSION_STAMP_KEY",
    "CookieSession",
    "MissingAuthenticationSecretError",
    "authenticated_user",
    "authenticated_user_from_data",
    "github_stamp",
    "load_session",
    "mark_session_force_clear",
    "mark_session_max_age",
    "password_stamp",
    "session_matches_github_link",
    "session_matches_password",
    "session_seconds_left",
    "session_secret_key",
]
