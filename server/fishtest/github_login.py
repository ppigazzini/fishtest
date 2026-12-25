"""Learn which GitHub account a browser holds, through a GitHub App.

The OAuth 2.0 authorization code flow with PKCE (RFC 9700) for an app without
permissions. The server reads the id and the login of the account and drops the
tokens GitHub issues.
Details: docs/ui-reference.md (section: "GitHub account").
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlencode

import requests
from urllib3.exceptions import HTTPError
from valgebra import ValidationError, Validator

from fishtest.http.settings import (
    GITHUB_CLIENT_SECRET,
    GITHUB_LOGIN_CALLS_MAX,
    GITHUB_LOGIN_DEADLINE_S,
    public_url,
    secret_value,
)
from fishtest.schemas import github_account_schema, github_token_schema

if TYPE_CHECKING:
    from collections.abc import Mapping

AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"  # noqa: S105
ACCOUNT_URL = "https://api.github.com/user"
ISSUER = "https://github.com/login/oauth"
API_VERSION = "2026-03-10"
CALLBACK_PATH = "/login/github/callback"

FLOWS_KEY = "github_flows"
FLOWS_MAX = 3
# Room to log in to GitHub, before the ten minutes a code of GitHub is valid.
FLOW_SECONDS = 15 * 60
# Three flows share the session cookie, whose size is limited. As JSON, where a
# character outside ASCII takes 6 bytes or more.
NEXT_PAGE_MAX_BYTES = 256

ANSWER_MAX_BYTES = 64 * 1024
_TIMEOUT_S = 3

_NOT_CONFIRMED = "GitHub did not confirm the account. Try again."
_BUSY = "GitHub is busy. Try again in a few minutes."
_CANCELLED = "GitHub authorization was cancelled."
_EMAIL_UNVERIFIED = "Verify your primary email address on GitHub, then try again."

_calls = threading.BoundedSemaphore(GITHUB_LOGIN_CALLS_MAX)


class GitHubApp(NamedTuple):
    """The GitHub App of this site."""

    client_id: str
    client_secret: str
    site_url: str

    @property
    def callback_url(self) -> str:
        """The one callback URL registered with GitHub."""
        return self.site_url + CALLBACK_PATH


class GitHubAccount(NamedTuple):
    """A GitHub account: the id never changes, and the login can."""

    id: int
    login: str


class GitHubLoginError(Exception):
    """GitHub named no account: a message for the user and a reason for the log."""

    def __init__(self, message: str, reason: str) -> None:
        """Keep both texts; neither holds a code, a token or a secret."""
        super().__init__(message)
        self.reason = reason


def github_app() -> GitHubApp | None:
    """Return the configured GitHub App, or None while the feature is off."""
    client_id = os.environ.get("FISHTEST_GITHUB_CLIENT_ID", "").strip()
    client_secret = secret_value(GITHUB_CLIENT_SECRET)
    site_url = public_url()
    if not (client_id and client_secret and site_url):
        return None
    return GitHubApp(client_id, client_secret, site_url)


def start_flow(
    session_data: dict,
    app: GitHubApp,
    *,
    user: str | None,
    next_page: str = "/",
    linked_login: str | None = None,
) -> str:
    """Remember a flow in the session and return GitHub's URL for it.

    The flow links an account to `user`, or logs a visitor in when `user` is None.
    With `linked_login` it asks `user` to confirm a change with the account of that
    login, which is linked. A login and a confirmation lead to `next_page`.
    """
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    fits = len(json.dumps(next_page)) <= NEXT_PAGE_MAX_BYTES
    flows = _live_flows(session_data)
    flows.append(
        {
            "state": state,
            "verifier": verifier,
            "user": user,
            "confirm": linked_login is not None,
            "next": next_page if fits else "/",
            "expires": int(time.time()) + FLOW_SECONDS,
        },
    )
    session_data[FLOWS_KEY] = flows[-FLOWS_MAX:]
    query = {
        "response_type": "code",
        "client_id": app.client_id,
        "redirect_uri": app.callback_url,
        "state": state,
        "code_challenge": code_challenge(verifier),
        "code_challenge_method": "S256",
    }
    if user is None:
        # A login needs a GitHub account that exists.
        query["allow_signup"] = "false"
    elif linked_login is not None:
        query["login"] = linked_login
    else:
        # The browser can hold an account other than the one the user means.
        query["prompt"] = "select_account"
    return f"{AUTHORIZE_URL}?{urlencode(query)}"


def code_challenge(verifier: str) -> str:
    """Return the S256 challenge of a verifier (RFC 7636, section 4.2)."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def take_flow(session_data: dict, state: str) -> dict | None:
    """Remove the flow of a `state` from the session and return it, once."""
    flows = _live_flows(session_data)
    taken = None
    for flow in flows:
        if secrets.compare_digest(flow["state"].encode(), state.encode()):
            taken = flow
    session_data[FLOWS_KEY] = [flow for flow in flows if flow is not taken]
    if not session_data[FLOWS_KEY]:
        del session_data[FLOWS_KEY]
    return taken


def _live_flows(session_data: dict) -> list[dict]:
    now = time.time()
    return [f for f in session_data.get(FLOWS_KEY, []) if now < f["expires"]]


def authorized_account(
    app: GitHubApp,
    flow: dict,
    answer: Mapping[str, str],
) -> GitHubAccount:
    """Return the account GitHub's answer to a flow stands for.

    `answer` maps the query parameters of the callback. Raise GitHubLoginError
    when GitHub names no account.
    """
    issuer = answer.get("iss")
    if issuer is not None and issuer != ISSUER:
        raise _refused(reason="issuer", value=issuer)
    if error := answer.get("error"):
        if error == "access_denied":
            raise GitHubLoginError(_CANCELLED, error)
        raise _refused(reason="error", value=error)
    code = answer.get("code")
    if not code:
        raise _refused(reason="no-code")
    if not _calls.acquire(blocking=False):
        raise _busy(reason="too-many-calls")
    try:
        return _exchange(app, code, flow["verifier"])
    except (
        requests.RequestException,
        HTTPError,
        OSError,
        ValueError,
    ) as e:
        # The type alone: the text can hold what GitHub sent.
        raise _refused(reason="exception", value=type(e).__name__) from None
    finally:
        _calls.release()


def _exchange(app: GitHubApp, code: str, verifier: str) -> GitHubAccount:
    deadline = time.monotonic() + GITHUB_LOGIN_DEADLINE_S
    # A session of its own keeps GitHub's cookies from the next user's calls, and
    # reads no proxy or ~/.netrc login of the host.
    with requests.Session() as session:
        session.trust_env = False
        token = _call(
            session,
            deadline,
            requests.Request(
                "POST",
                TOKEN_URL,
                headers={"Accept": "application/json"},
                data={
                    "client_id": app.client_id,
                    "client_secret": app.client_secret,
                    "code": code,
                    "redirect_uri": app.callback_url,
                    "code_verifier": verifier,
                },
            ),
        )
        if isinstance(token, dict) and "error" in token:
            if token["error"] == "unverified_user_email":
                raise GitHubLoginError(_EMAIL_UNVERIFIED, token["error"])
            raise _refused(reason="token-error", value=token["error"])
        _check(github_token_schema, token, "token-answer")
        account = _call(
            session,
            deadline,
            requests.Request(
                "GET",
                ACCOUNT_URL,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token['access_token']}",
                    "X-GitHub-Api-Version": API_VERSION,
                },
            ),
        )
        _check(github_account_schema, account, "account-answer")
        return GitHubAccount(account["id"], account["login"])


def _call(
    session: requests.Session,
    deadline: float,
    request: requests.Request,
) -> Any:  # noqa: ANN401
    """Return the JSON a call answers, read before the deadline of the flow."""
    prepared = session.prepare_request(request)
    prepared.headers["Accept-Encoding"] = "identity"
    with session.send(
        prepared,
        timeout=_TIMEOUT_S,
        stream=True,
        # A redirect would send the secret or the token to another address.
        allow_redirects=False,
    ) as response:
        if response.status_code == requests.codes.too_many or (
            response.status_code == requests.codes.forbidden
            and (
                "retry-after" in response.headers
                or response.headers.get("x-ratelimit-remaining") == "0"
            )
        ):
            raise _busy(reason="status", value=response.status_code)
        body = b""
        # One read of the socket at a time: the timeout bounds each, and the
        # deadline their sum.
        while chunk := response.raw.read1(ANSWER_MAX_BYTES):
            body += chunk
            if len(body) > ANSWER_MAX_BYTES:
                raise _refused(reason="answer-too-long")
            if time.monotonic() > deadline:
                raise _busy(reason="deadline")
    return json.loads(body)


def _check(schema: Validator, answer: object, name: str) -> None:
    try:
        schema.validate(answer)
    except ValidationError:
        # The error quotes the answer, which can hold a token.
        raise _refused(reason="invalid", value=name) from None


def _refused(*, reason: str, value: object = "") -> GitHubLoginError:
    return GitHubLoginError(_NOT_CONFIRMED, _log_field(reason, value))


def _busy(*, reason: str, value: object = "") -> GitHubLoginError:
    return GitHubLoginError(_BUSY, _log_field(reason, value))


def _log_field(reason: str, value: object) -> str:
    """Return a reason and what GitHub or a browser sent as one short, escaped field."""
    if not value:
        return reason
    # Another JSON value of GitHub can be nested too deep to write.
    text = str(value) if isinstance(value, str | int) else type(value).__name__
    return f"{reason} {text[:64]!r}"
