# ruff: noqa: ANN201, ANN206, D100, D101, D102, S105
import base64
import json
import re
import time
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

import test_support
from test_github_login import GitHubTestCase

from fishtest.github_login import GitHubAccount
from fishtest.http.cookie_session import (
    AUTHENTICATED_AT_KEY,
    CONFIRMED_AT_KEY,
    SESSION_COOKIE_NAME,
    SESSION_STAMP_KEY,
    password_stamp,
    session_is_confirmed,
)
from fishtest.http.settings import CONFIRMATION_SECONDS, FAILED_LOGIN_BURST

TOKEN = {"api_token": "create", "api_token_scope": "read", "api_token_lifetime": "30"}
CONFIRM_FIRST = "Confirm that it is you, then make the change again."


class ConfirmationTestCase(GitHubTestCase):
    def setUp(self):
        super().setUp()
        user = self.userdb.users.find_one({"username": self.username})
        self.addCleanup(self.userdb.users.replace_one, {"_id": user["_id"]}, user)
        self.addCleanup(self.userdb.api_tokens.delete_many, {"username": self.username})

    def grow_old(self, client=None, **session):
        """Give the browser a session whose login is no proof any more."""
        login_time = int(time.time()) - CONFIRMATION_SECONDS
        test_support.set_session(
            client or self.client,
            {
                "user": self.username,
                SESSION_STAMP_KEY: password_stamp(self.username, self.password),
                AUTHENTICATED_AT_KEY: login_time,
                **session,
            },
        )

    def session(self, client=None):
        payload = (client or self.client).cookies[SESSION_COOKIE_NAME].split(".", 1)[0]
        return json.loads(base64.b64decode(payload))

    def begin(self):
        """Start a confirmation with GitHub and return its request."""
        response = self.post("/login/confirm")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["cache-control"], "no-store")
        url = urlsplit(response.headers["location"])
        self.assertEqual(url.netloc, "github.com")
        return dict(parse_qsl(url.query))

    def is_confirmed(self):
        """Report whether the page offers the forms of a confirmed session."""
        return 'id="api_token_form"' in self.page()

    def changes(self):
        """Yield each change that needs a confirmation: its name, path and form."""
        yield "token", "/user", TOKEN
        yield "revocation", "/user", {**TOKEN, "api_token": "revoke"}
        yield "email", "/user", {"user": self.username, "email": "new@example.com"}
        yield "link", "/user", {"github": "link"}
        yield "unlink", "/user", {"github": "unlink", "github_login": "octocat"}
        yield "passkey", "/user", {"passkey": "add", "passkey_name": "Mine"}
        yield "passkey removal", "/user", {"passkey": "remove", "passkey_id": "x"}
        yield "recovery code", "/user", {"recovery_code": "create"}
        yield "linked account", "/login/github/link", {"github_id": "2"}

    def pending_link(self):
        """Return the part of a session that waits to link a second account."""
        account = GitHubAccount(2, "hubot")
        key = self.userdb.propose_github_link(self.username, account)
        return {"github_pending": key}

    def state(self):
        """Return what the changes would alter."""
        return (
            self.userdb.users.find_one({"username": self.username}),
            self.userdb.get_api_tokens(self.username),
            self.stored(),
        )


class TestChanges(ConfirmationTestCase):
    def assert_each_refused(self):
        before = self.state()
        for name, path, form in self.changes():
            with self.subTest(change=name):
                response = self.post(path, **form)
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["location"], "/user")
                self.assertIn(CONFIRM_FIRST, self.page())
                self.assertEqual(self.state(), before)

    def test_an_old_login_changes_nothing(self):
        for linked in (False, True):
            with self.subTest(linked=linked):
                test_support.authenticate_client(self.client, username=self.username)
                if linked:
                    self.link()
                self.userdb.create_api_token(self.username, "read", 30)
                self.grow_old(**self.pending_link())
                self.assert_each_refused()

    def test_an_expired_confirmation_changes_nothing(self):
        proved_at = int(time.time()) - CONFIRMATION_SECONDS
        self.grow_old(**{CONFIRMED_AT_KEY: proved_at}, **self.pending_link())
        self.assert_each_refused()

    def test_a_confirmation_opens_them(self):
        self.grow_old(**{CONFIRMED_AT_KEY: int(time.time())})
        self.assertIn("Copy this <code>read</code>", self.post("/user", **TOKEN).text)
        with mock.patch("fishtest.views.email_valid", lambda email: (True, email)):
            self.post("/user", user=self.username, email="new@example.com")
        user = self.userdb.users.find_one({"username": self.username})
        self.assertEqual(user["email"], "new@example.com")
        self.link()

    def test_a_change_does_not_renew_the_confirmation(self):
        proved_at = int(time.time()) - CONFIRMATION_SECONDS + 60
        self.grow_old(**{CONFIRMED_AT_KEY: proved_at})
        self.post("/user", **TOKEN)
        session = self.session()
        self.assertEqual(session[CONFIRMED_AT_KEY], proved_at)

    def test_other_changes_need_no_confirmation(self):
        self.grow_old()
        repo = "https://github.com/someone/Stockfish"
        email = self.userdb.get_user(self.username)["email"]
        self.post("/user", user=self.username, email=email, tests_repo=repo)
        user = self.userdb.users.find_one({"username": self.username})
        self.assertEqual(user["tests_repo"], repo)

    def test_the_old_password_is_the_proof_of_a_new_one(self):
        self.grow_old()
        new = {"password": self.new_password, "password2": self.new_password}
        for old, stored in (
            ("wrong-password", self.password),
            (self.password, self.new_password),
        ):
            self.post("/user", user=self.username, old_password=old, **new)
            user = self.userdb.users.find_one({"username": self.username})
            self.assertEqual(user["password"], stored)

    def test_the_page_shows_the_forms_after_the_confirmation(self):
        forms = ("api_token_form", "github_link_form")
        self.assertTrue(self.is_confirmed())
        self.assertNotIn("readonly", self.page())
        self.grow_old()
        page = self.page()
        for form in forms:
            self.assertNotIn(f'id="{form}"', page)
        self.assertRegex(page, r'<input[^>]*id="email"[^>]*readonly')
        self.assertIn("Confirm with your password to link one", " ".join(page.split()))
        # One form serves the button of each section.
        self.assertEqual(page.count('id="confirm_form"'), 1)

    def test_a_forged_time(self):
        for value in (None, True, "9999999999", 1e12, [1]):
            with self.subTest(value=value):
                self.assertFalse(session_is_confirmed({CONFIRMED_AT_KEY: value}))


class TestPassword(ConfirmationTestCase):
    def setUp(self):
        super().setUp()
        self.grow_old()

    def test_the_page_asks_for_the_password(self):
        for page in (self.page("/login/confirm"), self.post("/login/confirm").text):
            self.assertIn('autocomplete="current-password"', page)
            self.assertNotIn("Confirm with GitHub", page)
            self.assertNotIn("Invalid password!", page)

    def test_the_password_confirms(self):
        with mock.patch("builtins.print") as log:
            response = self.post("/login/confirm", password=self.password)
        self.assertEqual(response.headers["location"], "/user")
        self.assertTrue(self.is_confirmed())
        self.assertIn("method: password (confirmation)", str(log.call_args_list))

    def test_a_wrong_password_counts_as_a_failed_login(self):
        wrong = {"password": "wrong"}
        for _ in range(FAILED_LOGIN_BURST):
            page = self.post("/login/confirm", **wrong).text
            self.assertIn("Invalid password!", page)
        page = self.post("/login/confirm", password=self.password).text
        self.assertIn("Too many failed logins from this address.", page)
        self.assertFalse(self.is_confirmed())

    def test_it_needs_a_login_and_the_csrf_token(self):
        form = {"password": self.password}
        response = self.client.post("/login/confirm", data=form)
        self.assertEqual(response.status_code, 403)
        response = self.post("/login/confirm", self.new_client(), **form)
        self.assertTrue(response.headers["location"].startswith("/login?next="))

    def test_a_linked_user_with_the_feature_off(self):
        self.grow_old(**{CONFIRMED_AT_KEY: int(time.time())})
        self.link()
        self.grow_old()
        with mock.patch.dict("os.environ", {"FISHTEST_GITHUB_CLIENT_ID": ""}):
            self.assertIn("Confirm with your password", self.page())
            self.post("/login/confirm", password=self.password)
            self.post("/user", github="unlink", github_login="octocat")
        self.assertIsNone(self.stored())


class TestGitHub(ConfirmationTestCase):
    def setUp(self):
        super().setUp()
        self.link()
        self.grow_old()

    def test_the_request_suggests_the_linked_account(self):
        query = self.begin()
        self.assertEqual(query["login"], "octocat")
        # GitHub answers at once when the browser is logged in there.
        self.assertNotIn("prompt", query)

    def test_the_linked_account_confirms(self):
        self.assertNotIn('type="password"', self.page() + self.page("/login/confirm"))
        state = self.begin()["state"]
        with mock.patch("builtins.print") as log:
            self.assertEqual(self.callback(state=state, code="code-1"), "/user")
        self.assertTrue(self.is_confirmed())
        self.assertIn("method: github (confirmation)", str(log.call_args_list))

    def test_a_password_does_not_confirm(self):
        self.post("/login/confirm", password=self.password)
        self.assertFalse(self.is_confirmed())

    def test_another_account_confirms_nothing(self):
        state = self.begin()["state"]
        self.github.account = {"id": 2, "login": "hubot"}
        with self.assertLogs("fishtest.views", "WARNING") as log:
            self.assertEqual(self.callback(state=state, code="code-1"), "/user")
        self.assertIn("not-the-linked-account", log.output[0])
        page = self.page()
        self.assertIn("GitHub named &#34;hubot&#34;", page)
        self.assertNotIn('id="api_token_form"', page)
        self.assertEqual(self.stored()["_id"], 1)

    def test_a_refusal_confirms_nothing(self):
        state = self.begin()["state"]
        self.assertEqual(self.callback(state=state, error="access_denied"), "/user")
        self.assertFalse(self.is_confirmed())

    def test_an_answer_confirms_once(self):
        state = self.begin()["state"]
        self.callback(state=state, code="code-1")
        flows = self.session()
        self.grow_old(**{k: v for k, v in flows.items() if k == "github_flows"})
        self.assertEqual(self.callback(state=state, code="code-1"), "/user")
        self.assertFalse(self.is_confirmed())

    def test_a_link_that_ended_meanwhile(self):
        state = self.begin()["state"]
        self.userdb.remove_github_link(self.username, "removed", removed_by="x")
        self.callback(state=state, code="code-1")
        self.assertFalse(self.is_confirmed())

    def test_the_flow_of_a_link_confirms_nothing(self):
        self.userdb.remove_github_link(self.username, "removed", removed_by="x")
        self.grow_old(**{CONFIRMED_AT_KEY: int(time.time()) - CONFIRMATION_SECONDS + 5})
        state = self.start()
        session = self.session()
        self.grow_old(github_flows=session["github_flows"])
        location = self.callback(state=state, code="code-1")
        self.assertEqual(location, "/login/github/link")
        self.assertFalse(self.is_confirmed())

    def test_another_host_leads_to_the_public_one(self):
        with mock.patch.dict("os.environ", {"FISHTEST_URL": "https://site.example"}):
            response = self.post("/login/confirm")
        self.assertEqual(response.headers["location"], "https://site.example/user")

    def test_the_way_out_without_github(self):
        page = re.sub(r"\s+", " ", self.page())
        self.assertIn("log out and log in with your password", page)
        test_support.authenticate_client(self.client, username=self.username)
        self.post("/user", github="unlink", github_login="octocat")
        self.assertIsNone(self.stored())
