# ruff: noqa: ANN201, ANN206, D100, D101, D102, S105, S106
import base64
import contextlib
import io
import json
import socket
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock
from urllib.parse import parse_qs, parse_qsl, urlsplit

import requests
import test_support
from pymongo.errors import AutoReconnect, DuplicateKeyError
from ui_user_test_case import UiUserTestCase
from urllib3 import HTTPResponse

from fishtest import github_login
from fishtest import userdb as userdb_module
from fishtest.http import settings
from fishtest.http.cookie_session import (
    AUTHENTICATED_AT_KEY,
    GITHUB_STAMP_KEY,
    SESSION_COOKIE_NAME,
    SESSION_STAMP_KEY,
    password_stamp,
)
from fishtest.schemas import github_link_schema
from utils import create_indexes, delta_update_users

SITE = "http://testserver"
SECRET = "client-secret-of-the-tests"
TOKEN = "ghu_token-of-the-tests"
ENVIRONMENT = {
    "FISHTEST_URL": SITE,
    "FISHTEST_GITHUB_CLIENT_ID": "Iv23tests",
    "FISHTEST_GITHUB_CLIENT_SECRET": SECRET,
}
APP = github_login.GitHubApp("Iv23tests", SECRET, SITE)


def setUpModule():
    # The index script opens a client when it is imported.
    unittest.addModuleCleanup(create_indexes.conn.close)


class FakeGitHub:
    """Answer the two calls of a callback, and keep what each sent."""

    def __init__(self, *, github_id=1, login="octocat"):
        self.sent = []
        self.token = {"access_token": TOKEN, "token_type": "bearer", "scope": ""}
        self.account = {"id": github_id, "login": login, "email": "a@example.com"}
        self.status = {}
        self.headers = {}
        self.body = {}

    def send(self, _adapter, request, **options):
        self.sent.append((request, options))
        url = request.url
        answer = self.token if url == github_login.TOKEN_URL else self.account
        body = self.body.get(url, json.dumps(answer).encode())
        response = requests.Response()
        response.status_code = self.status.get(url, 200)
        response.headers.update(self.headers.get(url, {}))
        response.url = url
        response.request = request
        response.raw = HTTPResponse(
            io.BytesIO(body) if isinstance(body, bytes) else body,
            preload_content=False,
        )
        return response

    def serve(self, test):
        patch = mock.patch.object(
            requests.adapters.HTTPAdapter,
            "send",
            autospec=True,
            side_effect=self.send,
        )
        patch.start()
        test.addCleanup(patch.stop)
        return self


class TestFlow(unittest.TestCase):
    def start(self, session, user="alice"):
        url = github_login.start_flow(session, APP, user=user)
        return dict(parse_qsl(urlsplit(url).query, strict_parsing=True)), url

    def test_challenge_of_rfc_7636_appendix_b(self):
        self.assertEqual(
            github_login.code_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
            "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        )

    def test_the_authorization_request(self):
        session = {}
        query, url = self.start(session)
        self.assertTrue(url.startswith("https://github.com/login/oauth/authorize?"))
        [flow] = session[github_login.FLOWS_KEY]
        self.assertEqual(
            query,
            {
                "response_type": "code",
                "client_id": "Iv23tests",
                "redirect_uri": f"{SITE}/login/github/callback",
                "state": flow["state"],
                "code_challenge": github_login.code_challenge(flow["verifier"]),
                "code_challenge_method": "S256",
                "prompt": "select_account",
            },
        )
        self.assertNotIn(flow["verifier"], url)

    def test_the_authorization_request_of_a_login(self):
        session = {}
        query, _ = self.start(session, user=None)
        self.assertNotIn("prompt", query)
        self.assertEqual(query["allow_signup"], "false")
        self.assertIsNone(session[github_login.FLOWS_KEY][0]["user"])

    def test_each_flow_is_taken_once_and_in_any_order(self):
        session = {}
        first, second = (self.start(session)[0]["state"] for _ in range(2))
        self.assertEqual(github_login.take_flow(session, second)["state"], second)
        self.assertIsNone(github_login.take_flow(session, second))
        self.assertEqual(github_login.take_flow(session, first)["state"], first)
        self.assertEqual(session, {})

    def test_no_other_state_takes_a_flow(self):
        session = {}
        state = self.start(session)[0]["state"]
        for other in ("", state[:-1], state + "x", "é"):
            self.assertIsNone(github_login.take_flow(session, other))
        self.assertIsNotNone(github_login.take_flow(session, state))

    def test_the_oldest_flow_makes_room(self):
        session = {}
        states = [self.start(session)[0]["state"] for _ in range(4)]
        kept = [flow["state"] for flow in session[github_login.FLOWS_KEY]]
        self.assertEqual(kept, states[1:])

    def test_a_flow_expires(self):
        session = {}
        state = self.start(session)[0]["state"]
        later = time.time() + github_login.FLOW_SECONDS
        with mock.patch.object(github_login.time, "time", return_value=later):
            self.assertIsNone(github_login.take_flow(session, state))
        self.assertEqual(session, {})


class TestApp(unittest.TestCase):
    def test_the_feature_needs_every_setting(self):
        with mock.patch.dict("os.environ", ENVIRONMENT):
            self.assertEqual(github_login.github_app(), APP)
            for name in ENVIRONMENT:
                with (
                    self.subTest(name=name),
                    mock.patch.dict("os.environ", {name: " "}),
                ):
                    self.assertIsNone(github_login.github_app())


class TestAuthorizedAccount(unittest.TestCase):
    flow = {"verifier": "verifier-of-the-tests"}  # noqa: RUF012

    def setUp(self):
        self.github = FakeGitHub().serve(self)

    def account(self, **answer):
        return github_login.authorized_account(
            APP, self.flow, answer or {"code": "code-1"}
        )

    def refusal(self, **answer):
        with self.assertRaises(github_login.GitHubLoginError) as caught:
            self.account(**answer)
        text = f"{caught.exception} {caught.exception.reason}"
        for secret in (SECRET, TOKEN, "code-1", self.flow["verifier"]):
            self.assertNotIn(secret, text)
        return str(caught.exception), caught.exception.reason

    def test_the_two_calls(self):
        self.assertEqual(self.account(), (1, "octocat"))
        (exchange, first), (account, second) = self.github.sent
        self.assertEqual(
            (exchange.method, exchange.url), ("POST", github_login.TOKEN_URL)
        )
        self.assertEqual(
            parse_qs(exchange.body, strict_parsing=True),
            {
                "client_id": ["Iv23tests"],
                "client_secret": [SECRET],
                "code": ["code-1"],
                "redirect_uri": [f"{SITE}/login/github/callback"],
                "code_verifier": ["verifier-of-the-tests"],
            },
        )
        self.assertEqual(exchange.headers["Accept"], "application/json")
        self.assertEqual(
            (account.method, account.url), ("GET", github_login.ACCOUNT_URL)
        )
        self.assertEqual(account.headers["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(account.headers["X-GitHub-Api-Version"], "2026-03-10")
        for options in (first, second):
            self.assertIs(options["verify"], True)
            self.assertEqual(options["timeout"], 3)

    def test_the_host_adds_no_proxy_and_no_login(self):
        proxies = {"HTTPS_PROXY": "http://proxy.example", "NETRC": __file__}
        with (
            mock.patch.dict("os.environ", proxies),
            mock.patch("requests.sessions.get_netrc_auth", return_value=("a", "b")),
        ):
            self.account()
        for request, options in self.github.sent:
            self.assertFalse(options["proxies"])
            self.assertNotIn("Basic", request.headers.get("Authorization", ""))

    def test_no_cookie_reaches_the_next_callback(self):
        self.github.headers[github_login.TOKEN_URL] = {"Set-Cookie": "_octo=1"}
        self.account()
        self.account()
        for request, _options in self.github.sent:
            self.assertNotIn("Cookie", request.headers)

    def test_a_redirect_is_not_followed(self):
        for url, calls in ((github_login.TOKEN_URL, 1), (github_login.ACCOUNT_URL, 2)):
            with self.subTest(url=url):
                self.github.sent.clear()
                self.github.status = {url: 307}
                self.github.headers = {url: {"Location": "https://evil.example/"}}
                self.github.body = {url: b""}
                self.refusal(code="code-1")
                self.assertEqual(len(self.github.sent), calls)

    def test_an_answer_that_names_no_account_makes_no_call(self):
        for answer, message in (
            ({"error": "access_denied"}, "cancelled"),
            ({"error": "application_suspended\n"}, "did not confirm"),
            ({"code": "code-1", "iss": "https://evil.example"}, "did not confirm"),
            ({"state": "s"}, "did not confirm"),
        ):
            with self.subTest(answer=answer):
                text, reason = self.refusal(**answer)
                self.assertIn(message, text)
                self.assertNotIn("\n", reason)
        self.assertEqual(self.github.sent, [])

    def test_the_issuer_of_github_is_accepted(self):
        self.assertEqual(self.account(code="code-1", iss=github_login.ISSUER).id, 1)

    def test_the_token_answer_is_checked(self):
        for token in (
            {"error": "bad_verification_code", "error_description": TOKEN},
            {"token_type": "bearer"},
            {"access_token": TOKEN},
            {"access_token": TOKEN, "token_type": "mac"},
            {"access_token": f"{TOKEN}\nX: y", "token_type": "bearer"},
            [TOKEN],
        ):
            with self.subTest(token=token):
                self.github.token = token
                self.refusal(code="code-1")
        self.assertEqual(
            {request.url for request, _ in self.github.sent}, {github_login.TOKEN_URL}
        )

    def test_the_token_type_has_no_case(self):
        self.github.token["token_type"] = "Bearer"
        self.assertEqual(self.account().id, 1)

    def test_an_error_nested_too_deep_to_write(self):
        self.github.body[github_login.TOKEN_URL] = (
            b'{"error": ' + b"[" * 30_000 + b"]" * 30_000 + b"}"
        )
        self.assertEqual(self.refusal(code="code-1")[1], "token-error 'list'")

    def test_an_unverified_email_is_named(self):
        self.github.token = {"error": "unverified_user_email"}
        self.assertIn("Verify your primary email", self.refusal(code="code-1")[0])

    def test_the_account_answer_is_checked(self):
        for field, value in (
            ("id", True),
            ("id", 0),
            ("id", -1),
            ("id", 2**63),
            ("id", "1"),
            ("login", "a b"),
            ("login", "<b>"),
            ("login", "a" * 40),
            ("login", None),
        ):
            with (
                self.subTest(field=field, value=value),
                mock.patch.dict(self.github.account, {field: value}),
            ):
                self.refusal(code="code-1")

    def test_a_login_managed_by_an_enterprise(self):
        self.github.account["login"] = "octo_corp"
        self.assertEqual(self.account().login, "octo_corp")

    def test_a_limit_of_github_is_named_and_another_403_is_not(self):
        for status, headers, message in (
            (429, {}, "GitHub is busy"),
            (403, {"Retry-After": "60"}, "GitHub is busy"),
            (403, {"X-RateLimit-Remaining": "0"}, "GitHub is busy"),
            (403, {"X-RateLimit-Remaining": "9"}, "did not confirm"),
        ):
            with self.subTest(status=status, headers=headers):
                url = github_login.ACCOUNT_URL
                self.github.status = {url: status}
                self.github.headers = {url: headers}
                self.github.body = {url: b'{"message": "no"}'}
                self.assertIn(message, self.refusal(code="code-1")[0])

    def test_bodies_that_are_no_answer(self):
        valid = json.dumps(self.github.token).encode()
        for body, reason in (
            (b"", "exception 'JSONDecodeError'"),
            (b"<html>", "exception 'JSONDecodeError'"),
            (b"[" * 60_000, "exception 'JSONDecodeError'"),
            (valid + b" " * github_login.ANSWER_MAX_BYTES, "answer-too-long"),
        ):
            with self.subTest(reason=reason):
                self.github.body = {github_login.TOKEN_URL: body}
                self.assertEqual(self.refusal(code="code-1")[1], reason)

    def test_a_failed_connection(self):
        with mock.patch.object(
            requests.adapters.HTTPAdapter,
            "send",
            side_effect=requests.ConnectionError(SECRET),
        ):
            self.assertEqual(
                self.refusal(code="code-1")[1], "exception 'ConnectionError'"
            )

    def test_calls_at_once_are_bounded(self):
        for _ in range(settings.GITHUB_LOGIN_CALLS_MAX):
            self.assertTrue(github_login._calls.acquire(blocking=False))
        try:
            self.assertIn("GitHub is busy", self.refusal(code="code-1")[0])
            self.assertEqual(self.github.sent, [])
        finally:
            github_login._calls.release(settings.GITHUB_LOGIN_CALLS_MAX)
        self.github.token = {}
        for _ in range(settings.GITHUB_LOGIN_CALLS_MAX + 1):
            self.assertIn("did not confirm", self.refusal(code="code-1")[0])


class TestDeadline(unittest.TestCase):
    def test_a_body_that_trickles_past_the_deadline(self):
        # A real socket: each byte comes within the timeout of one read, and the
        # body ends long after the deadline.
        server = socket.create_server(("127.0.0.1", 0))
        server.settimeout(2)
        self.addCleanup(server.close)
        stop = threading.Event()

        def trickle():
            try:
                connection, _ = server.accept()
            except TimeoutError:
                return
            with connection:
                connection.recv(65536)
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 9000\r\n\r\n")
                for _ in range(100):
                    if stop.wait(0.02):
                        return
                    try:
                        connection.sendall(b" ")
                    except OSError:
                        return

        thread = threading.Thread(target=trickle)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(stop.set)
        url = f"http://127.0.0.1:{server.getsockname()[1]}/"
        started = time.monotonic()
        with (
            mock.patch.object(github_login, "TOKEN_URL", url),
            mock.patch.object(github_login, "GITHUB_LOGIN_DEADLINE_S", 0.2),
            self.assertRaises(github_login.GitHubLoginError) as caught,
        ):
            github_login.authorized_account(APP, {"verifier": "v"}, {"code": "c"})
        self.assertEqual(caught.exception.reason, "deadline")
        self.assertLess(time.monotonic() - started, 2)


TOKEN_FORM = {"api_token_scope": "write", "api_token_lifetime": "90"}


class GitHubTestCase(UiUserTestCase):
    username = "TestGitHubUser"
    other = "TestGitHubOther"
    new_password = "Another-Horse-Battery-7!"

    def setUp(self):
        environment = mock.patch.dict("os.environ", ENVIRONMENT)
        environment.start()
        self.addCleanup(environment.stop)
        self.userdb = self.rundb.userdb
        self.addCleanup(self.clear)
        self.userdb.users.update_one(
            {"username": self.username},
            {"$set": {"password": self.password, "pending": False, "blocked": False}},
        )
        self.userdb.clear_cache()
        self.github = FakeGitHub().serve(self)
        self.client = self.new_client()
        test_support.authenticate_client(self.client, username=self.username)

    def clear(self):
        for collection in (
            self.userdb.github_links,
            self.userdb.github_pending_links,
            self.userdb.github_events,
        ):
            collection.delete_many({})
        self.userdb.users.delete_many({"username": self.other})
        self.userdb.clear_cache()

    def new_client(self):
        client = test_support.make_test_client(
            rundb=self.rundb, include_api=True, include_views=True
        )
        client.follow_redirects = False
        return client

    def page(self, url="/user", client=None):
        response = (client or self.client).get(url, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return response.text

    def post(self, url, client=None, **data):
        client = client or self.client
        csrf = test_support.extract_csrf_token(self.page("/rate_limits", client))
        return client.post(url, data={"csrf_token": csrf, **data})

    def start(self, client=None):
        response = self.post("/user", client, github="link")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return dict(parse_qsl(urlsplit(response.headers["location"]).query))["state"]

    def callback(self, client=None, **answer):
        response = (client or self.client).get("/login/github/callback", params=answer)
        self.assertEqual((response.status_code, response.content), (303, b""))
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.headers["location"]

    def authorize(self, client=None):
        state = self.start(client)
        self.assertEqual(
            self.callback(client, state=state, code="code-1"), "/login/github/link"
        )

    def confirm(self, client=None):
        return self.post(
            "/login/github/link", client, github_id=str(self.github.account["id"])
        )

    def link(self):
        self.authorize()
        self.assertEqual(self.confirm().headers["location"], "/user")
        self.assertIsNotNone(self.stored())

    def stored(self):
        user = self.userdb.users.find_one({"username": self.username})
        return self.userdb.github_links.find_one({"user_id": user["_id"]})

    def kinds(self):
        return [e["kind"] for e in self.userdb.get_github_events(self.username)]

    def make_other(self, *, approver=False):
        test_support.ensure_active_user(self.userdb, self.other)
        if approver:
            self.userdb.users.update_one(
                {"username": self.other}, {"$set": {"groups": ["group:approvers"]}}
            )
        self.userdb.clear_cache()
        client = self.new_client()
        test_support.authenticate_client(client, username=self.other)
        return client


class TestLink(GitHubTestCase):
    def test_link_an_account(self):
        self.assertIn("No GitHub account is linked", self.page())
        self.authorize()
        self.assertIsNone(self.stored())
        response = self.client.get("/login/github/link")
        self.assertIn("<strong>octocat</strong> (id 1)", response.text)
        self.assertIn(f"<strong>{self.username}</strong>", response.text)
        self.assertEqual(
            response.headers["content-security-policy"], "frame-ancestors 'none'"
        )
        self.assertEqual(response.headers["cross-origin-opener-policy"], "same-origin")
        self.assertEqual(self.confirm().headers["location"], "/user")
        link = self.stored()
        self.assertEqual((link["_id"], link["login"]), (1, "octocat"))
        self.assertIn("Linked: <strong>octocat</strong> (id 1)", self.page())
        self.assertEqual(self.kinds(), ["linked"])

    def test_nothing_else_of_github_is_kept(self):
        with mock.patch("builtins.print") as log:
            self.link()
        for text in (
            str(list(self.userdb.github_links.find())),
            str(list(self.userdb.github_events.find())),
            str(self.client.cookies),
            str(log.call_args_list),
        ):
            for secret in (TOKEN, SECRET, "code-1", "a@example.com", self.password):
                self.assertNotIn(secret, text)

    def test_a_flow_needs_a_post_with_the_csrf_token(self):
        response = self.client.post("/user", data={"github": "link"})
        self.assertEqual(response.status_code, 403)
        response = self.client.get("/user", params={"github": "link"})
        self.assertEqual(response.status_code, 200)

    def test_a_flow_needs_a_login(self):
        client = self.new_client()
        response = self.post("/user", client, github="link")
        self.assertIn("/login?next=", response.headers["location"])
        self.assertEqual(
            self.callback(client, state="x", code="code-1"), "/login?next=%2F"
        )
        self.assertEqual(self.github.sent, [])

    def test_a_callback_needs_its_flow_and_works_once(self):
        state = self.start()
        for answer in ({}, {"state": "x", "code": "code-1"}):
            self.assertEqual(self.callback(**answer), "/user")
        self.assertEqual(self.github.sent, [])
        self.assertIn("The GitHub request has expired", self.page())
        self.assertEqual(
            self.callback(state=state, code="code-1"), "/login/github/link"
        )
        self.assertEqual(self.callback(state=state, code="code-1"), "/user")
        self.assertEqual(len(self.github.sent), 2)

    def test_a_callback_of_another_users_flow(self):
        state = self.start()
        other = self.make_other()
        self.assertEqual(self.callback(other, state=state, code="code-1"), "/user")
        # A login keeps nothing of the session before it. Were one to hold the flow
        # of another user, it would still be refused.
        session = {
            "user": self.username,
            SESSION_STAMP_KEY: password_stamp(self.username, self.password),
            AUTHENTICATED_AT_KEY: int(time.time()),
        }
        url = github_login.start_flow(session, APP, user=self.other)
        test_support.set_session(self.client, session)
        state = dict(parse_qsl(urlsplit(url).query))["state"]
        self.assertEqual(self.callback(state=state, code="code-1"), "/user")
        self.assertEqual(self.github.sent, [])

    def test_a_refusal_is_shown_and_logged(self):
        state = self.start()
        with self.assertLogs("fishtest.views", "WARNING") as log:
            self.assertEqual(
                self.callback(state=state, error="access_denied", code="code-1"),
                "/user",
            )
        self.assertEqual(
            [record.getMessage() for record in log.records],
            [
                f"GitHub authorization failed for user: {self.username}, "
                "from: testclient, reason: access_denied"
            ],
        )
        self.assertIn("GitHub authorization was cancelled.", self.page())

    def test_each_refusal_is_logged_with_its_address(self):
        session = {
            "user": self.username,
            SESSION_STAMP_KEY: password_stamp(self.username, self.password),
            AUTHENTICATED_AT_KEY: int(time.time()),
        }
        url = github_login.start_flow(session, APP, user=self.other)
        test_support.set_session(self.client, session)
        state = dict(parse_qsl(urlsplit(url).query))["state"]
        with self.assertLogs("fishtest.views", "WARNING") as log:
            self.callback(state="x", code="code-1")
            self.callback(state=state, code="code-1")
        failure = f"GitHub authorization failed for user: {self.username}, "
        self.assertEqual(
            [record.getMessage() for record in log.records],
            [
                f"{failure}from: testclient, reason: unknown-state",
                f"{failure}from: testclient, reason: flow-of-another-user",
            ],
        )

    def test_a_link_asks_no_password(self):
        self.authorize()
        self.assertNotIn('type="password"', self.page("/login/github/link"))

    def test_the_account_a_page_named_is_the_one_it_links(self):
        self.authorize()
        self.assertIn('name="github_id" value="1"', self.page("/login/github/link"))
        self.github.account = {"id": 2, "login": "hubot"}
        self.authorize()
        for github_id in ("1", "", "2x"):
            with self.subTest(github_id=github_id):
                response = self.post("/login/github/link", github_id=github_id)
                self.assertIn("This page named another GitHub account", response.text)
                self.assertIn("<strong>hubot</strong> (id 2)", response.text)
                self.assertIsNone(self.stored())
        self.confirm()
        self.assertEqual(self.stored()["login"], "hubot")

    def test_a_dead_link_holds_no_account(self):
        password = "p"  # noqa: S105
        for deleted in (True, False):
            with self.subTest(deleted=deleted):
                self.clear()
                self.make_other()
                users = self.userdb.users
                users.update_one(
                    {"username": self.other}, {"$set": {"password": password}}
                )
                account = github_login.GitHubAccount(1, "octocat")
                key = self.userdb.propose_github_link(self.other, account)
                self.assertIsNone(
                    self.userdb.confirm_github_link(self.other, password, key)
                )
                if deleted:
                    users.delete_one({"username": self.other})
                else:
                    users.update_one(
                        {"username": self.other}, {"$set": {"password": "q"}}
                    )
                self.link()
                self.assertEqual(self.stored()["_id"], 1)

    def test_two_requests_for_one_account(self):
        first, second = (
            self.userdb.propose_github_link(
                self.username, github_login.GitHubAccount(1, "octocat")
            )
            for _ in range(2)
        )
        find = self.userdb.github_links.find_one
        with mock.patch.object(self.userdb, "github_links") as links:
            links.find_one.return_value = None
            links.insert_one.side_effect = DuplicateKeyError("")
            error = self.userdb.confirm_github_link(self.username, self.password, first)
        self.assertIn("another request was faster", error)
        self.assertEqual(self.kinds(), [])
        self.assertIsNone(find({"_id": 1}))
        self.assertIsNone(
            self.userdb.confirm_github_link(self.username, self.password, second)
        )

    def test_a_page_view_consumes_nothing(self):
        self.authorize()
        self.client.get("/login/github/link")
        self.client.head("/login/github/link")
        self.confirm()
        self.assertIsNotNone(self.stored())

    def test_a_pending_link_expires(self):
        self.authorize()
        self.userdb.github_pending_links.update_many(
            {}, {"$set": {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}}
        )
        self.assertEqual(self.confirm().headers["location"], "/user")
        self.assertIsNone(self.stored())

    def test_a_pending_link_is_of_one_user_and_used_once(self):
        self.authorize()
        [pending] = self.userdb.github_pending_links.find()
        self.make_other()
        self.assertIsNotNone(
            self.userdb.confirm_github_link(self.other, "p", pending["_id"])
        )
        self.confirm()
        self.assertEqual(self.userdb.github_pending_links.count_documents({}), 0)
        self.assertEqual(self.confirm().headers["location"], "/user")
        self.assertEqual(self.kinds(), ["linked"])

    def test_one_github_account_has_one_user(self):
        self.link()
        other = self.make_other()
        self.authorize(other)
        self.assertEqual(self.confirm(other).headers["location"], "/user")
        page = self.page(client=other)
        self.assertIn("the GitHub account octocat is linked to another user", page)
        self.assertIn("No GitHub account is linked", page)
        self.assertEqual(self.userdb.github_links.count_documents({}), 1)
        self.assertEqual(self.userdb.get_github_events(self.other), [])

    def test_one_user_has_one_github_account(self):
        self.authorize()
        key = self.userdb.propose_github_link(
            self.username, github_login.GitHubAccount(2, "hubot")
        )
        self.confirm()
        self.assertIn(
            "your account has a GitHub account",
            self.userdb.confirm_github_link(self.username, self.password, key),
        )
        response = self.post("/user", github="link")
        self.assertEqual(response.headers["location"], "/user")
        self.assertIn("Unlink your GitHub account first.", self.page())
        self.assertEqual(self.stored()["login"], "octocat")

    def test_another_host_starts_no_flow(self):
        with mock.patch.dict("os.environ", {"FISHTEST_URL": "https://site.example"}):
            response = self.post("/user", github="link")
        self.assertEqual(response.headers["location"], "https://site.example/user")

    def test_the_session_cookie_holds_three_flows(self):
        for _ in range(4):
            state = self.start()
        self.assertEqual(
            self.callback(state=state, code="code-1"), "/login/github/link"
        )

    def test_the_feature_off(self):
        self.link()
        with mock.patch.dict("os.environ", {"FISHTEST_GITHUB_CLIENT_ID": ""}):
            # The user keeps the link, its history and the way to end it.
            page = self.page()
            self.assertIn("was linked", page.partition('id="github-events"')[2])
            self.assertIn("Linked: <strong>octocat</strong> (id 1)", page)
            self.assertIn("Login with GitHub is off", page)
            self.assertNotIn("Link GitHub account", page)
            response = self.post("/user", github="link")
            self.assertEqual(response.status_code, 404)
            for path in ("/login/github/callback", "/login/github/link"):
                self.assertEqual(self.client.get(path).status_code, 404)
            approver = self.make_other(approver=True)
            url = f"/user/{self.username}"
            self.assertIn("Remove GitHub link", self.page(url, approver))
            self.post("/user", github="unlink", github_password=self.password)
            self.assertIsNone(self.stored())
            self.assertIn("was unlinked", self.page())
            self.userdb.github_events.delete_many({})
            self.assertNotIn("github-account", self.page())
            self.assertNotIn("github-account", self.page(url, approver))

    def test_an_approver_ends_a_link_with_the_feature_off(self):
        self.link()
        approver = self.make_other(approver=True)
        with mock.patch.dict("os.environ", {"FISHTEST_GITHUB_CLIENT_ID": ""}):
            self.post(f"/user/{self.username}", approver, github="remove")
        self.assertIsNone(self.stored())


class TestUnlink(GitHubTestCase):
    def setUp(self):
        super().setUp()
        self.link()

    def test_unlink(self):
        self.post("/user", github="unlink")
        self.assertIsNone(self.stored())
        self.assertEqual(self.kinds(), ["unlinked", "linked"])

    def test_a_linked_user_types_no_password(self):
        page = self.page()
        self.assertNotIn('name="api_token_password"', page)
        self.assertEqual(page.count('name="old_password"'), 1)
        self.post("/user", api_token="create", **TOKEN_FORM)
        self.assertIn("write", self.userdb.get_api_tokens(self.username))
        user = self.userdb.users.find_one({"username": self.username})
        self.addCleanup(self.userdb.users.replace_one, {"_id": user["_id"]}, user)
        self.addCleanup(self.userdb.api_tokens.delete_many, {"username": self.username})
        form = {"user": self.username, "email": "linked@example.com"}
        with mock.patch("fishtest.views.email_valid", lambda email: (True, email)):
            self.post("/user", **form)
        user = self.userdb.users.find_one({"username": self.username})
        self.assertEqual(user["email"], "linked@example.com")

    def test_a_password_change_asks_the_old_password(self):
        new = {"password": self.new_password, "password2": self.new_password}
        email = self.userdb.get_user(self.username)["email"]
        for old in ({}, {"old_password": "wrong-password"}):
            self.post("/user", user=self.username, email=email, **new, **old)
            user = self.userdb.users.find_one({"username": self.username})
            self.assertEqual(user["password"], self.password)
        self.assertIsNotNone(self.stored())

    def test_an_unlinked_user_types_the_password(self):
        self.post("/user", github="unlink")
        self.post("/user", api_token="create", **TOKEN_FORM)
        self.assertEqual(self.userdb.get_api_tokens(self.username), {})
        self.assertIn('name="api_token_password"', self.page())

    def test_the_user_cannot_use_the_approvers_button(self):
        for url in ("/user", f"/user/{self.username}"):
            self.post(url, github="remove")
        self.assertIsNotNone(self.stored())
        other = self.make_other()
        self.post(f"/user/{self.username}", other, github="remove")
        self.assertIsNotNone(self.stored())

    def test_an_approver_removes_the_link(self):
        approver = self.make_other(approver=True)
        url = f"/user/{self.username}"
        self.assertIn("<strong>octocat</strong> (id 1)", self.page(url, approver))
        self.post(url, approver, github="unlink")
        self.assertIsNotNone(self.stored())
        with mock.patch("builtins.print") as log:
            self.post(url, approver, github="remove")
        self.assertIn(f"by: {self.other}", str(log.call_args_list))
        self.assertIsNone(self.stored())
        self.assertEqual(self.kinds(), ["removed", "linked"])

    def test_a_block_and_an_unblock_remove_the_link(self):
        approver = self.make_other(approver=True)
        for blocked in ("1", "0"):
            if self.stored() is None:
                key = self.userdb.propose_github_link(
                    self.username, github_login.GitHubAccount(1, "octocat")
                )
                self.userdb.confirm_github_link(self.username, self.password, key)
            self.post(
                f"/user/{self.username}", approver, user=self.username, blocked=blocked
            )
            self.assertIsNone(self.stored())

    def test_a_block_of_a_user_deleted_from_the_database(self):
        approver = self.make_other(approver=True)
        user = self.userdb.get_user(self.username)
        self.userdb.users.delete_one({"_id": user["_id"]})
        self.addCleanup(self.userdb.users.insert_one, user)
        response = self.post(
            f"/user/{self.username}", approver, user=self.username, blocked="1"
        )
        self.assertEqual(response.status_code, 404)

    def test_a_password_change_removes_the_link(self):
        user = self.userdb.get_user(self.username)
        self.post(
            "/user",
            user=self.username,
            old_password=self.password,
            password=self.new_password,
            password2=self.new_password,
            email=user["email"],
            tests_repo=self.tests_repo,
        )
        self.assertIsNone(self.stored())
        self.assertEqual(self.kinds(), ["password_changed", "linked"])
        self.assertIn("was unlinked by a password change", self.page())

    def test_a_password_written_to_the_database_ends_the_link(self):
        self.assertIsNotNone(self.userdb.github_link(self.username))
        self.userdb.users.update_one(
            {"username": self.username}, {"$set": {"password": self.new_password}}
        )
        # The user cached here still has the old password, and does not count.
        self.assertIsNone(self.userdb.github_link(self.username))
        self.assertIsNone(self.stored())
        self.assertEqual(self.kinds(), ["password_changed", "linked"])

    def test_a_link_confirmed_with_a_password_since_replaced(self):
        self.userdb.remove_github_link(self.username, "unlinked")
        key = self.userdb.propose_github_link(
            self.username, github_login.GitHubAccount(1, "octocat")
        )
        self.userdb.users.update_one(
            {"username": self.username}, {"$set": {"password": self.new_password}}
        )
        self.userdb.confirm_github_link(self.username, self.password, key)
        self.assertIsNone(self.userdb.github_link(self.username))

    def test_a_removed_user_leaves_nothing(self):
        self.userdb.propose_github_link(
            self.username, github_login.GitHubAccount(2, "hubot")
        )
        user = self.userdb.users.find_one({"username": self.username})
        self.userdb.remove_user(user, "approver")
        self.addCleanup(self.userdb.users.insert_one, user)
        for collection in (
            self.userdb.github_links,
            self.userdb.github_pending_links,
            self.userdb.github_events,
        ):
            self.assertEqual(collection.count_documents({}), 0)


class TestLogin(GitHubTestCase):
    def setUp(self):
        super().setUp()
        self.link()
        self.visitor = self.new_client()

    def begin(self, client=None, **form):
        """Press the button of the login page, and return the state of the flow."""
        response = self.post("/login/github", client or self.visitor, **form)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["cache-control"], "no-store")
        url = urlsplit(response.headers["location"])
        self.assertEqual(url.netloc, "github.com")
        return dict(parse_qsl(url.query))["state"]

    def log_in(self, client=None, **form):
        client = client or self.visitor
        state = self.begin(client, **form)
        return self.callback(client, state=state, code="code-1")

    def session(self, client=None):
        cookie = (client or self.visitor).cookies.get(SESSION_COOKIE_NAME)
        return json.loads(base64.b64decode(cookie.strip('"').split(".", 1)[0]))

    def access(self, client=None):
        """Report whether a page and `/api` take the client for a user."""
        client = client or self.visitor
        return (
            client.get("/upload").status_code == 200,
            client.post("/api/actions", json={}).status_code == 200,
        )

    def replay(self, session):
        """Return a client that sends an older session."""
        client = self.new_client()
        test_support.set_session(client, session)
        return client

    def assert_open(self, client=None):
        self.assertEqual(self.access(client), (True, True))

    def assert_ended(self, client=None):
        # `/api` first: a page empties the session it refuses.
        client = client or self.visitor
        self.assertEqual(client.post("/api/actions", json={}).status_code, 401)
        self.assertEqual(self.access(client), (False, False))

    def set_user(self, **fields):
        self.userdb.users.update_one({"username": self.username}, {"$set": fields})
        self.userdb.clear_cache()

    def test_log_in(self):
        self.assertEqual(self.access(), (False, False))
        user = self.userdb.users.find_one({"username": self.username})
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            self.assertEqual(self.log_in(), "/")
        self.assert_open()
        self.assertEqual(self.session()["user"], self.username)
        self.assertIn(
            f"Login of user: {self.username}, method: github, from: testclient\n",
            log.getvalue(),
        )
        self.assertIn("Last login with it", self.page("/user", self.visitor))
        self.assertEqual(self.userdb.users.find_one({"_id": user["_id"]}), user)

    def test_a_password_login_is_logged_too(self):
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            self.post(
                "/login", self.visitor, username=self.username, password=self.password
            )
        self.assertIn(
            f"Login of user: {self.username}, method: password, from: testclient\n",
            log.getvalue(),
        )

    def test_the_session_is_new_and_holds_no_secret(self):
        self.visitor.get("/login")
        before = self.session()
        state = self.begin()
        self.callback(self.visitor, state=state, code="code-1")
        session = self.session()
        self.assertEqual(
            set(session),
            {
                "user",
                SESSION_STAMP_KEY,
                AUTHENTICATED_AT_KEY,
                GITHUB_STAMP_KEY,
                "remember_max_age",
            },
        )
        self.page("/rate_limits", self.visitor)
        self.assertNotEqual(self.session()["csrf_token"], before["csrf_token"])
        for secret in (TOKEN, SECRET, self.password, self.stored()["link_id"], state):
            self.assertNotIn(secret, json.dumps(session))

    def test_the_button_is_there_with_the_feature(self):
        self.assertIn("Login with GitHub", self.page("/login", self.visitor))
        with mock.patch.dict("os.environ", {"FISHTEST_GITHUB_CLIENT_ID": ""}):
            self.assertNotIn("Login with GitHub", self.page("/login", self.visitor))
            response = self.post("/login/github", self.visitor)
            self.assertEqual(response.status_code, 404)

    def test_a_login_starts_with_a_post_and_the_csrf_token(self):
        self.assertEqual(self.visitor.get("/login/github").status_code, 405)
        response = self.visitor.post("/login/github")
        self.assertEqual(response.status_code, 403)
        # The login page a 403 shows posts to its own address, and has no button.
        self.assertNotIn("Login with GitHub", response.text)

    def test_a_site_that_opened_the_page_loses_the_window(self):
        for client, url in (
            (self.visitor, "/login"),
            (self.visitor, "/signup"),
            (self.client, "/user"),
        ):
            with self.subTest(url=url):
                headers = client.get(url).headers
                # Browsers ignore the header when it comes twice.
                self.assertEqual(
                    headers.get_list("cross-origin-opener-policy"), ["same-origin"]
                )

    def test_the_button_names_what_the_site_reads(self):
        for url, label in (
            ("/login", "Login with GitHub"),
            ("/signup", "Register with GitHub"),
        ):
            with self.subTest(url=url):
                page = self.page(url, self.visitor)
                button = page.partition('action="/login/github"')[2]
                button = button.partition("</form>")[0]
                self.assertIn(label, button)
                self.assertIn("only the id and login of your GitHub account", button)
                # The logo needs the permission of GitHub.
                self.assertNotIn("fa-github", button)

    def test_the_login_leads_to_the_page_asked_for(self):
        page = self.page("/upload", self.visitor)
        self.assertIn('name="next" value="/upload"', page)
        path = "/tests/finished?ltc_only=1&page=2"
        for value, target in (
            (path, path),
            ("", "/"),
            ("//evil.example", "/"),
            ("https://evil.example/", "/"),
            ("/\\evil.example", "/"),
            ("/\tevil.example", "/"),
            ("/" + "x" * 254, "/"),
            ("/" + "x" * 253, "/" + "x" * 253),
            ("/" + "\U0001f41f" * 250, "/"),
        ):
            with self.subTest(value=value):
                self.assertEqual(self.log_in(self.new_client(), next=value), target)

    def test_three_flows_with_long_pages_fit_the_cookie(self):
        states = [self.begin(next="/" + "x" * 253) for _ in range(3)]
        self.assertEqual(
            self.callback(self.visitor, state=states[0], code="code-1"),
            "/" + "x" * 253,
        )

    def test_a_github_account_without_a_user(self):
        # One that shows the email of the user, as an attacker can arrange.
        email = self.userdb.get_user(self.username)["email"]
        self.github.account = {"id": 2, "login": "hubot", "email": email}
        self.assertEqual(self.log_in(next="/upload"), "/signup")
        page = self.page("/signup", self.visitor)
        self.assertIn("<strong>hubot</strong> (id 2)", page)
        self.assertNotIn('type="password"', page)
        self.assertIn('href="/login?next=%2Fuser"', page)
        self.assertEqual(self.access(), (False, False))

    def test_a_cancelled_login_keeps_the_page_asked_for(self):
        state = self.begin(next="/upload")
        with self.assertLogs("fishtest.views", "WARNING"):
            location = self.callback(self.visitor, state=state, error="access_denied")
        self.assertEqual(location, "/login?next=%2Fupload")
        self.assertIn("cancelled", self.page(location, self.visitor))

    def test_both_logins_refuse_the_same_users(self):
        for fields, message in (
            ({"blocked": True}, "Your account is blocked."),
            ({"pending": True}, "Your account is pending approval. If you recently"),
            ({"blocked": True, "pending": True}, "Your account is blocked."),
        ):
            with self.subTest(fields=fields):
                self.set_user(blocked=False, pending=False)
                self.set_user(**fields)
                before = self.userdb.users.find_one({"username": self.username})
                client = self.new_client()
                self.assertEqual(self.log_in(client), "/login?next=%2F")
                self.assertIn(message, self.page("/login", client))
                self.assertEqual(self.access(client), (False, False))
                response = self.post(
                    "/login", client, username=self.username, password=self.password
                )
                self.assertIn(message, response.text)
                self.assertEqual(self.access(client), (False, False))
                after = self.userdb.users.find_one({"username": self.username})
                self.assertEqual(after, before)
        self.set_user(blocked=False, pending=False)
        self.assertEqual(self.log_in(), "/")

    def test_a_removed_user(self):
        user = self.userdb.users.find_one({"username": self.username})
        self.userdb.users.delete_one({"_id": user["_id"]})
        self.addCleanup(self.userdb.users.insert_one, user)
        self.assertEqual(self.log_in(), "/signup")
        # The GitHub account is free for the next user.
        self.assertEqual(self.userdb.github_links.count_documents({}), 0)

    def test_failed_passwords_do_not_stop_it(self):
        for _ in range(settings.FAILED_LOGIN_BURST + 1):
            userdb_module.failed_logins.record(self.username, "testclient")
        self.addCleanup(userdb_module.failed_logins.clear)
        self.assertEqual(self.log_in(), "/")

    def test_a_password_written_to_the_database_ends_it(self):
        self.log_in()
        self.set_user(password=self.new_password)
        self.assert_ended()
        self.assertEqual(self.log_in(), "/signup")
        self.assertIsNone(self.stored())
        self.assertEqual(self.kinds(), ["password_changed", "linked"])

    def test_the_end_of_the_link_ends_it_for_good(self):
        approver = self.make_other(approver=True)
        url = f"/user/{self.username}"
        for end in (
            lambda: self.post("/user", github="unlink", github_password=self.password),
            lambda: self.post(url, approver, github="remove"),
            lambda: self.post(url, approver, user=self.username, blocked="1"),
        ):
            with self.subTest():
                client = self.new_client()
                self.log_in(client)
                self.assert_open(client)
                session = self.session(client)
                self.assert_open(self.replay(session))
                end()
                self.assertIsNone(self.stored())
                self.set_user(blocked=False)
                self.assert_ended(client)
                # A later link of the same account revives no older session.
                key = self.userdb.propose_github_link(
                    self.username, github_login.GitHubAccount(1, "octocat")
                )
                self.assertIsNone(
                    self.userdb.confirm_github_link(self.username, self.password, key)
                )
                self.assert_ended(self.replay(session))

    def test_the_settings_end_it(self):
        self.log_in()
        session = self.session()
        self.assert_open(self.replay(session))
        for name, value in (
            ("FISHTEST_GITHUB_CLIENT_ID", ""),
            ("FISHTEST_GITHUB_CLIENT_SECRET", "the-next-secret"),
        ):
            with (
                self.subTest(name=name),
                mock.patch.dict("os.environ", {name: value}),
            ):
                self.assert_ended(self.replay(session))
                self.assert_open(self.client)

    def test_a_forged_or_dropped_stamp(self):
        self.log_in()
        self.assert_open(self.replay(self.session()))
        for stamp in ("", "0" * 64, None, 1):
            self.assert_ended(self.replay(self.session() | {GITHUB_STAMP_KEY: stamp}))

    def test_an_unlink_ends_the_session_of_github_that_made_it(self):
        self.log_in()
        self.post("/user", self.visitor, github="unlink")
        self.assertIsNone(self.stored())
        self.assert_ended()
        self.assert_open(self.client)

    def test_a_password_change_keeps_the_session_that_made_it(self):
        self.log_in()
        second = self.new_client()
        self.log_in(second)
        self.post(
            "/user",
            self.visitor,
            user=self.username,
            old_password=self.password,
            password=self.new_password,
            password2=self.new_password,
            email=self.userdb.get_user(self.username)["email"],
            tests_repo=self.tests_repo,
        )
        self.assert_open()
        self.assert_ended(second)
        self.assertIsNone(self.stored())

    def test_it_lasts_as_long_as_a_password_login(self):
        for choice, lifetime in (("1", 400), ("0", 30)):
            client = self.new_client()
            client.cookies.set("login_remember_me", choice)
            self.log_in(client)
            session = self.session(client)
            for days, opens in ((lifetime - 1, True), (lifetime, False)):
                with self.subTest(choice=choice, days=days):
                    login_time = int(time.time()) - days * 86400
                    client = self.replay(session | {AUTHENTICATED_AT_KEY: login_time})
                    self.assertEqual(self.access(client), (opens, opens))

    def test_remember_me_of_the_login_page(self):
        for choice, lifetime in (("1", "max-age=34560000"), ("0", None)):
            client = self.new_client()
            client.cookies.set("login_remember_me", choice)
            state = self.begin(client)
            response = client.get(
                "/login/github/callback", params={"state": state, "code": "code-1"}
            )
            header = response.headers["set-cookie"].lower()
            self.assertIn(lifetime or SESSION_COOKIE_NAME, header)
            self.assertEqual("max-age" in header, lifetime is not None)

    def test_a_login_updates_the_link_and_no_other(self):
        self.github.account = {"id": 1, "login": "renamed"}
        self.log_in()
        link = self.stored()
        self.assertEqual(link["login"], "renamed")
        github_link_schema.validate(link)
        self.assertEqual(self.kinds(), ["linked"])

    def test_a_visitor_who_logged_in_meanwhile(self):
        state = self.begin()
        self.post(
            "/login", self.visitor, username=self.username, password=self.password
        )
        self.assertEqual(
            self.callback(self.visitor, state=state, code="code-1"), "/user"
        )
        self.assert_open()
        # The login form of another tab holds the token of the session before.
        response = self.visitor.post("/login/github", data={"csrf_token": "old"})
        self.assertEqual(
            (response.status_code, response.headers["location"]), (302, "/tests")
        )

    def test_a_flow_of_a_visitor_links_nothing(self):
        # A login keeps no flow of the session before it. Were one to hold it, it
        # would still be refused.
        session = {
            "user": self.username,
            SESSION_STAMP_KEY: password_stamp(self.username, self.password),
            AUTHENTICATED_AT_KEY: int(time.time()),
        }
        url = github_login.start_flow(session, APP, user=None)
        test_support.set_session(self.visitor, session)
        state = dict(parse_qsl(urlsplit(url).query))["state"]
        sent = len(self.github.sent)
        self.assertEqual(
            self.callback(self.visitor, state=state, code="code-1"), "/user"
        )
        self.assertEqual(len(self.github.sent), sent)

    def test_another_host_starts_no_login(self):
        with mock.patch.dict("os.environ", {"FISHTEST_URL": "https://site.example"}):
            response = self.post("/login/github", self.visitor, next="/upload")
        self.assertEqual(
            response.headers["location"], "https://site.example/login?next=%2Fupload"
        )


class TestCleanup(GitHubTestCase):
    def test_a_user_the_script_deletes_leaves_nothing(self):
        self.link()
        self.userdb.propose_github_link(
            self.username, github_login.GitHubAccount(2, "hubot")
        )
        user = self.userdb.users.find_one({"username": self.username})
        self.addCleanup(
            self.userdb.users.replace_one, {"_id": user["_id"]}, user, upsert=True
        )
        self.userdb.users.update_one(
            {"_id": user["_id"]},
            {"$set": {"registration_time": datetime.now(UTC) - timedelta(days=30)}},
        )
        self.userdb.clear_cache()
        delta_update_users.cleanup_users(self.rundb)
        self.assertIsNone(self.userdb.users.find_one({"_id": user["_id"]}))
        for collection in (
            self.userdb.github_links,
            self.userdb.github_pending_links,
            self.userdb.github_events,
        ):
            self.assertEqual(collection.count_documents({}), 0)


class SignupTestCase(GitHubTestCase):
    signup_username = "NewGitHubUser"

    def setUp(self):
        super().setUp()
        self.addCleanup(
            self.userdb.users.delete_many, {"username": self.signup_username}
        )
        self.visitor = self.new_client()
        captcha = mock.patch.dict("os.environ", {"FISHTEST_CAPTCHA_SECRET": "x"})
        captcha.start()
        self.addCleanup(captcha.stop)
        # The form looks up the domain of the address, and example.com has no mail.
        email = mock.patch(
            "fishtest.views.email_valid", side_effect=lambda address: (True, address)
        )
        email.start()
        self.addCleanup(email.stop)

    def begin(self, client=None, **answer):
        client = client or self.visitor
        response = self.post("/login/github", client, next="/signup")
        state = dict(parse_qsl(urlsplit(response.headers["location"]).query))["state"]
        return self.callback(client, state=state, **(answer or {"code": "code-1"}))

    def captcha(self, *_args, **_kwargs):
        return mock.Mock(json=lambda: {"success": True})

    def register(self, client=None, **form):
        with mock.patch("fishtest.views.requests.post", self.captcha):
            fields = {
                "username": self.signup_username,
                "password": self.signup_password,
                "password2": self.signup_password,
                "email": "new-github@example.com",
                "g-recaptcha-response": "x",
            }
            return self.post("/signup", client or self.visitor, **(fields | form))

    def new_user(self):
        return self.userdb.users.find_one({"username": self.signup_username})

    def linked(self):
        return self.userdb.github_links.find_one({"_id": 1})


class TestSignup(SignupTestCase):
    def test_register_and_link(self):
        self.assertIn("Register with GitHub", self.page("/signup", self.visitor))
        self.assertEqual(self.begin(), "/signup")
        page = self.page("/signup", self.visitor)
        self.assertIn("<strong>octocat</strong> (id 1)", page)
        self.assertIn('value="octocat"', page)
        self.assertNotIn("Register with GitHub", page)
        self.assertNotIn('type="password"', page)
        self.assertIsNone(self.linked())
        response = self.register(link_github="1")
        self.assertEqual(response.headers["location"], "/login")
        user = self.new_user()
        self.assertTrue(user["pending"])
        self.assertEqual(self.linked()["user_id"], user["_id"])
        # Neither login opens before the approval, and both do after it.
        self.assertEqual(self.begin(), "/signup")
        self.assertIn("pending approval", self.page("/signup", self.visitor))
        self.userdb.users.update_one({"_id": user["_id"]}, {"$set": {"pending": False}})
        self.assertEqual(self.begin(), "/signup")
        self.assertIn("octocat", self.page("/user", self.visitor))

    def test_a_form_that_named_no_account_registers_with_a_password(self):
        # Another tab brought the GitHub account after the form was drawn.
        self.begin()
        self.assertEqual(self.register().headers["location"], "/login")
        self.assertEqual(self.new_user()["password"], self.signup_password)
        self.assertIsNone(self.linked())
        self.assertNotIn("octocat", self.page("/signup", self.visitor))

    def test_an_expired_account_creates_no_user(self):
        self.begin()
        self.userdb.github_pending_links.update_many(
            {}, {"$set": {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}}
        )
        response = self.register(link_github="1")
        self.assertIn("The GitHub request has expired.", response.text)
        self.assertIsNone(self.new_user())

    def test_an_error_of_the_form_keeps_the_account(self):
        self.begin()
        response = self.register(link_github="1", username="x")
        self.assertIn("(id 1)", response.text)
        self.assertEqual(self.register(link_github="1").headers["location"], "/login")
        self.assertIsNotNone(self.linked())

    def test_an_error_of_the_form_keeps_the_username(self):
        self.begin()
        page = self.register(username="chosen", tests_repo="x", link_github="1").text
        self.assertIn('value="chosen"', page)
        self.assertIn('name="link_github" value="1"', page)

    def test_the_account_the_form_named_is_the_one_it_links(self):
        self.begin()
        self.github.account = {"id": 2, "login": "hubot"}
        self.begin()
        response = self.register(link_github="1")
        self.assertIn("This page named another GitHub account", response.text)
        self.assertIn("<strong>hubot</strong> (id 2)", response.text)
        self.assertIsNone(self.new_user())

    def test_an_account_that_expires_during_the_captcha(self):
        self.begin()

        def answer(*_args, **_kwargs):
            self.userdb.github_pending_links.delete_many({})
            return mock.Mock(json=lambda: {"success": True})

        with mock.patch.object(self, "captcha", side_effect=answer):
            response = self.register(link_github="1")
        self.assertIn("The GitHub request has expired.", response.text)
        self.assertIn("Register with GitHub", response.text)
        self.assertIsNone(self.new_user())

    def test_a_link_that_fails_leaves_no_user(self):
        for failure in (
            mock.patch.object(
                self.userdb, "confirm_github_link", side_effect=AutoReconnect
            ),
            # An approver rejects the user in between.
            mock.patch.object(self.userdb, "_login_state", return_value=None),
        ):
            self.begin()
            with failure:
                response = self.register(link_github="1")
            self.assertEqual(response.status_code, 200)
            self.assertIn("GitHub", response.text)
            self.assertIn("Register with GitHub", response.text)
            self.assertIsNone(self.new_user())
            self.assertIsNone(self.linked())
        self.begin()
        self.assertEqual(self.register(link_github="1").headers["location"], "/login")

    def test_another_host_leads_to_the_form(self):
        with mock.patch.dict("os.environ", {"FISHTEST_URL": "https://site.example"}):
            response = self.post("/login/github", self.visitor, next="/signup")
        self.assertEqual(response.headers["location"], "https://site.example/signup")

    def test_an_account_linked_in_the_meantime(self):
        self.begin()
        key = self.userdb.propose_github_link(
            self.username, github_login.GitHubAccount(1, "octocat")
        )
        self.userdb.confirm_github_link(self.username, self.password, key)
        self.assertIn("Not linked", self.register(link_github="1").text)
        self.assertIsNone(self.new_user())
        self.assertEqual(self.linked()["user_id"], self.stored()["user_id"])

    def test_a_linked_account_logs_in(self):
        self.link()
        self.assertEqual(self.begin(), "/signup")
        self.assertIn(self.username, self.page("/user", self.visitor))

    def test_the_account_waits_for_this_visitor_alone(self):
        self.begin()
        [pending] = self.userdb.github_pending_links.find()
        for username, signup in ((self.username, False), (None, True)):
            found = self.userdb.proposed_github_link(username, pending["_id"])
            self.assertEqual(found is not None, signup)
        # One of a user is not taken by a sign-up.
        key = self.userdb.propose_github_link(
            self.username, github_login.GitHubAccount(2, "hubot")
        )
        self.assertIsNotNone(
            self.userdb.confirm_github_link(
                self.username, self.password, key, signup=True
            )
        )
        self.assertNotIn("octocat", self.page("/signup", self.new_client()))

    def test_a_cancelled_request_returns_to_the_form(self):
        with self.assertLogs("fishtest.views", "WARNING"):
            self.assertEqual(self.begin(error="access_denied"), "/signup")
        self.assertIn("cancelled", self.page("/signup", self.visitor))

    def test_a_login_no_username_can_hold(self):
        self.github.account = {"id": 1, "login": "octo-cat"}
        self.begin()
        self.assertNotIn('value="octo-cat"', self.page("/signup", self.visitor))

    def test_the_feature_off(self):
        with mock.patch.dict("os.environ", {"FISHTEST_GITHUB_CLIENT_ID": ""}):
            self.assertNotIn("Register with GitHub", self.page("/signup", self.visitor))
            self.assertEqual(self.register().headers["location"], "/login")

    def test_an_account_that_waited_when_the_feature_went_off(self):
        self.begin()
        with mock.patch.dict("os.environ", {"FISHTEST_GITHUB_CLIENT_ID": ""}):
            self.assertNotIn("octocat", self.page("/signup", self.visitor))
            response = self.register(link_github="1")
        self.assertIn("The GitHub request has expired.", response.text)
        self.assertIsNone(self.new_user())


class TestUserWithoutPassword(SignupTestCase):
    """A user registered with GitHub, whose only login it is."""

    def setUp(self):
        super().setUp()
        self.addCleanup(
            self.userdb.api_tokens.delete_many, {"username": self.signup_username}
        )
        self.begin()
        form = {"password": "", "password2": "", "link_github": "1"}
        self.assertEqual(self.register(**form).headers["location"], "/login")
        self.userdb.users.update_one(
            {"username": self.signup_username}, {"$set": {"pending": False}}
        )
        self.userdb.clear_cache()
        self.assertEqual(self.begin(), "/signup")

    def worker_call(self, password):
        body = {"worker_info": {"username": self.signup_username}, "password": password}
        return self.visitor.post("/api/request_version", json=body).status_code

    def test_the_pages_show_no_password(self):
        self.assertNotIn("password", self.new_user())
        page = self.page("/user", self.visitor)
        self.assertIn("This account has no password", page)
        self.assertIn("It is the only login of the account", page)
        self.assertNotIn('type="password"', page)
        self.assertNotIn("Unlink GitHub account", page)
        self.assertIn("was linked", page)

    def test_no_password_opens_the_user(self):
        for password in ("", "None", "null", self.signup_password):
            with self.subTest(password=password):
                client = self.new_client()
                self.post(
                    "/login", client, username=self.signup_username, password=password
                )
                self.assertEqual(client.get("/user").status_code, 302)
                self.assertEqual(self.worker_call(password), 401)

    def test_a_token_runs_the_worker(self):
        response = self.post("/user", self.visitor, api_token="create", **TOKEN_FORM)
        token = response.text.partition('id="new-api-token"')[2]
        token = token.partition(">")[2].partition("<")[0]
        self.assertEqual(self.worker_call(token), 200)

    def test_the_profile_form_sets_no_password(self):
        with mock.patch("fishtest.views.email_valid", lambda email: (True, email)):
            self.post(
                "/user",
                self.visitor,
                user=self.signup_username,
                email="moved@example.com",
                password=self.new_password,
                password2=self.new_password,
            )
        user = self.new_user()
        self.assertEqual(user["email"], "moved@example.com")
        self.assertNotIn("password", user)

    def test_nobody_removes_the_only_login(self):
        approver = self.make_other(approver=True)
        url = f"/user/{self.signup_username}"
        self.assertNotIn("Remove GitHub link", self.page(url, approver))
        self.post("/user", self.visitor, github="unlink")
        self.post(url, approver, github="remove")
        for blocked in ("1", "0"):
            self.post(url, approver, user=self.signup_username, blocked=blocked)
            self.assertEqual(self.visitor.get("/user").status_code, 302)
            self.assertIsNotNone(self.linked())
        self.begin()
        self.assertEqual(self.visitor.get("/user").status_code, 200)

    def test_a_password_written_to_the_database_replaces_the_link(self):
        self.userdb.users.update_one(
            {"username": self.signup_username},
            {"$set": {"password": self.new_password}},
        )
        self.assertIsNone(self.userdb.github_link(self.signup_username))
        self.assertEqual(self.worker_call(self.new_password), 200)


class TestIndexes(GitHubTestCase):
    def test_the_index_script(self):
        with mock.patch.object(create_indexes, "db", self.rundb.db):
            for name in ("github_links", "github_pending_links", "github_events"):
                getattr(create_indexes, f"create_{name}_indexes")()
                self.addCleanup(self.rundb.db[name].drop_indexes)
        links = self.rundb.db["github_links"].index_information()
        self.assertTrue(links["user_id_1"]["unique"])
        for name in ("github_pending_links", "github_events"):
            index = self.rundb.db[name].index_information()["expires_at_1"]
            self.assertEqual(index["expireAfterSeconds"], 0)
        self.link()


if __name__ == "__main__":
    unittest.main()
