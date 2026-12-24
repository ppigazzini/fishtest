# ruff: noqa: ANN201, ANN206, D100, D101, D102, S105, S106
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
from ui_user_test_case import UiUserTestCase
from urllib3 import HTTPResponse

from fishtest import github_login
from fishtest.http import settings
from fishtest.http.cookie_session import (
    AUTHENTICATED_AT_KEY,
    SESSION_STAMP_KEY,
    epoch_milliseconds,
    password_stamp,
)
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

    def confirm(self, client=None, password=None):
        return self.post(
            "/login/github/link", client, password=password or self.password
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
        self.assertEqual(self.callback(client, state="x", code="code-1"), "/user")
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
                "from testclient: access_denied"
            ],
        )
        self.assertIn("GitHub authorization was cancelled.", self.page())

    def test_the_password_confirms(self):
        self.authorize()
        response = self.confirm(password="wrong-password")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Invalid password!", response.text)
        self.assertIsNone(self.stored())
        self.confirm()
        self.assertIsNotNone(self.stored())

    def test_a_wrong_password_counts_as_a_failed_login(self):
        self.authorize()
        for _ in range(settings.FAILED_LOGIN_BURST):
            self.confirm(password="wrong-password")
        self.assertIn("Too many failed logins", self.confirm().text)
        self.assertIsNone(self.stored())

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
        self.assertFalse(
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
        password = self.userdb.get_user(self.other)["password"]
        self.assertEqual(
            self.confirm(other, password=password).headers["location"], "/user"
        )
        page = self.page(client=other)
        self.assertIn("Not linked: this GitHub account", page)
        self.assertIn("No GitHub account is linked", page)
        self.assertEqual(self.userdb.github_links.count_documents({}), 1)
        self.assertEqual(self.userdb.get_github_events(self.other), [])

    def test_one_user_has_one_github_account(self):
        self.authorize()
        key = self.userdb.propose_github_link(
            self.username, github_login.GitHubAccount(2, "hubot")
        )
        self.confirm()
        self.assertFalse(
            self.userdb.confirm_github_link(self.username, self.password, key)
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
            page = self.page()
            self.assertNotIn("github-account", page)
            self.assertNotIn("github-notices", page)
            response = self.post("/user", github="link")
            self.assertEqual(response.status_code, 404)
            for path in ("/login/github/callback", "/login/github/link"):
                self.assertEqual(self.client.get(path).status_code, 404)
            approver = self.make_other(approver=True)
            url = f"/user/{self.username}"
            self.assertIn("Remove GitHub link", self.page(url, approver))
            self.post(url, approver, github="remove")
            self.assertIsNone(self.stored())


class TestUnlink(GitHubTestCase):
    def setUp(self):
        super().setUp()
        self.link()

    def test_unlink_needs_the_password(self):
        self.post("/user", github="unlink", github_password="wrong-password")
        self.assertIsNotNone(self.stored())
        self.post("/user", github="unlink", github_password=self.password)
        self.assertIsNone(self.stored())
        self.assertEqual(self.kinds(), ["unlinked", "linked"])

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
        self.assertEqual(response.status_code, 302)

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


class TestNotices(GitHubTestCase):
    def notices(self, client=None, url="/tests"):
        page = self.page(url, client)
        return page.partition('id="github-notices"')[2].partition("</form>")[0]

    def dismiss(self, client=None):
        newest = self.notices(client).partition('name="newest" value="')[2]
        response = self.post(
            "/user", client, github="dismiss", newest=newest.partition('"')[0]
        )
        self.assertEqual(response.headers["location"], "/user")

    def second_session(self):
        client = self.new_client()
        test_support.authenticate_client(client, username=self.username)
        return client

    def test_each_session_shows_a_link_until_it_dismisses_it(self):
        second = self.second_session()
        self.assertEqual(self.notices(second), "")
        self.link()
        for client in (self.client, second, self.second_session()):
            self.assertIn("(id 1) was linked on", self.notices(client))
            self.assertIn("Change your password", self.notices(client))
        self.dismiss()
        self.assertEqual(self.notices(), "")
        self.assertIn("was linked", self.notices(second))
        self.dismiss(second)
        self.userdb.remove_github_link(self.username, "removed", removed_by="x")
        for client in (self.client, second):
            text = self.notices(client)
            self.assertIn("was unlinked by an approver", text)
            self.assertNotIn("was linked", text)

    def test_a_dismissal_hides_no_notice_the_page_did_not_show(self):
        self.link()
        [shown] = self.userdb.get_github_events(self.username)
        newest = str(epoch_milliseconds(shown["at"]))
        time.sleep(0.01)
        self.userdb.remove_github_link(self.username, "removed", removed_by="x")
        self.post("/user", github="dismiss", newest=newest)
        self.assertIn("by an approver", self.notices())

    def test_a_dismissal_reaches_no_later_than_now(self):
        for newest in ("", "x", "-1", "٣", "9" * 400):
            self.post("/user", github="dismiss", newest=newest)
        time.sleep(0.01)
        self.link()
        self.assertIn("was linked", self.notices())

    def test_a_login_shows_the_changes_of_the_last_days(self):
        self.link()
        for days, shown in (
            (settings.GITHUB_NOTICE_DAYS - 1, True),
            (settings.GITHUB_NOTICE_DAYS + 1, False),
        ):
            with self.subTest(days=days):
                self.userdb.github_events.update_many(
                    {}, {"$set": {"at": datetime.now(UTC) - timedelta(days=days)}}
                )
                self.assertEqual(bool(self.notices(self.second_session())), shown)

    def test_a_long_session_shows_a_change_made_during_it(self):
        self.link()
        self.userdb.github_events.update_many(
            {}, {"$set": {"at": datetime.now(UTC) - timedelta(days=200)}}
        )
        client = self.new_client()
        test_support.set_session(
            client,
            {
                "user": self.username,
                SESSION_STAMP_KEY: password_stamp(self.username, self.password),
                AUTHENTICATED_AT_KEY: int(time.time()) - 300 * 86400,
                "remember_max_age": settings.SESSION_REMEMBER_ME_MAX_AGE_SECONDS,
            },
        )
        self.assertIn("was linked", self.notices(client))

    def test_fragments_and_anonymous_pages_read_no_events(self):
        self.link()
        with mock.patch.object(
            self.userdb, "get_github_events", side_effect=AssertionError
        ):
            self.page("/tests", self.new_client())
            fragment = self.client.get(
                "/tests/machines", headers={"HX-Request": "true"}
            )
        self.assertEqual(fragment.status_code, 200)

    def test_an_error_page_shows_the_notice(self):
        self.link()
        response = self.client.get("/no-such-page")
        self.assertEqual(response.status_code, 404)
        self.assertIn("github-notices", response.text)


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
