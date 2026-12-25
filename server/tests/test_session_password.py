# ruff: noqa: ANN201, D100, D101, D102
import base64
import contextlib
import io
import json
import time
import unittest
from datetime import UTC, datetime
from unittest import mock

import test_support
from ui_user_test_case import UiUserTestCase

from fishtest.http.cookie_session import (
    AUTHENTICATED_AT_KEY,
    SESSION_COOKIE_NAME,
    SESSION_STAMP_KEY,
    password_stamp,
)
from fishtest.http.session_middleware import _enforce_size_limit, session_signer

NEW_PASSWORD = "Corr3ct-H0rse-Battery-Staple-Zebra!"
GATED_PAGE = "/tests/machines?q=abc"
DAY = 24 * 60 * 60


class SessionTestCase(UiUserTestCase):
    """Log clients in and report what their sessions open."""

    username = "TestSessionUser"

    def setUp(self):
        super().setUp()
        self.userdb = self.rundb.userdb

    def tearDown(self):
        self.userdb.users.update_one(
            {"username": self.username},
            {"$set": {"password": self.password, "blocked": False}},
        )
        self.userdb.clear_cache()

    def anonymous_client(self):
        return test_support.make_test_client(
            rundb=self.rundb,
            include_api=True,
            include_views=True,
        )

    def logged_in_client(self, **form):
        client = self.anonymous_client()
        page = client.get("/login")
        response = client.post(
            "/login",
            data={
                "username": self.username,
                "password": self.password,
                "csrf_token": test_support.extract_csrf_token(page.text),
                **form,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        return client

    def post_profile(self, client, *, old_password=None, new_password=""):
        page = client.get("/user")
        return client.post(
            "/user",
            data={
                "csrf_token": test_support.extract_csrf_token(page.text),
                "user": self.username,
                "old_password": self.password if old_password is None else old_password,
                "password": new_password,
                "password2": new_password,
                "email": "",
                "tests_repo": self.tests_repo,
            },
            follow_redirects=False,
        )

    def opens_a_gated_page(self, client):
        return client.get(GATED_PAGE, follow_redirects=False).status_code == 200

    def opens_gated_json(self, client):
        return client.post("/api/actions", json={}).status_code == 200

    def session_cookie(self, client):
        return client.cookies.get(SESSION_COOKIE_NAME)

    def session_data(self, client):
        payload = self.session_cookie(client).strip('"').split(".", 1)[0]
        return json.loads(base64.b64decode(payload))


class TestSessionFollowsThePassword(SessionTestCase):
    def test_login_opens_gated_routes(self):
        client = self.logged_in_client()
        self.assertTrue(self.opens_a_gated_page(client))
        self.assertTrue(self.opens_gated_json(client))

    def test_password_change_ends_every_other_session(self):
        changer, other = self.logged_in_client(), self.logged_in_client()
        self.assertEqual(
            self.post_profile(changer, new_password=NEW_PASSWORD).status_code, 303
        )
        self.assertFalse(self.opens_gated_json(other))
        self.assertFalse(self.opens_a_gated_page(other))

    def test_the_form_of_the_password_keeps_the_repository(self):
        client = self.logged_in_client()
        repo = "https://github.com/someone/Stockfish"
        self.userdb.save_tests_repo(self.username, repo)
        self.addCleanup(self.userdb.save_tests_repo, self.username, self.tests_repo)
        page = client.get("/user").text
        form = {
            "csrf_token": test_support.extract_csrf_token(page),
            "user": self.username,
            "old_password": self.password,
            "password": NEW_PASSWORD,
            "password2": NEW_PASSWORD,
        }
        response = client.post("/user", data=form, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        user = self.userdb.read_user(self.username)
        self.assertEqual((user["password"], user["tests_repo"]), (NEW_PASSWORD, repo))

    def test_ended_session_is_a_logged_out_session(self):
        changer, other = self.logged_in_client(), self.logged_in_client()
        self.post_profile(changer, new_password=NEW_PASSWORD)
        response = other.get("/user", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["location"].startswith("/login?next="))
        # The next request finds no user in the cookie either.
        self.assertNotIn(self.username, str(self.session_data(other)))

    def test_public_page_still_serves_an_ended_session(self):
        changer, other = self.logged_in_client(), self.logged_in_client()
        self.post_profile(changer, new_password=NEW_PASSWORD)
        response = other.get("/tests", follow_redirects=False)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="run-tables-poller"', response.text)

    def test_browser_that_changed_the_password_stays_logged_in(self):
        changer = self.logged_in_client()
        self.post_profile(changer, new_password=NEW_PASSWORD)
        self.assertTrue(self.opens_a_gated_page(changer))
        self.assertTrue(self.opens_gated_json(changer))

    def test_new_login_works_after_the_change(self):
        changer = self.logged_in_client()
        self.post_profile(changer, new_password=NEW_PASSWORD)
        self.password = NEW_PASSWORD
        try:
            self.assertTrue(self.opens_a_gated_page(self.logged_in_client()))
        finally:
            self.password = type(self).password

    def test_refused_change_keeps_every_session(self):
        changer, other = self.logged_in_client(), self.logged_in_client()
        self.post_profile(changer, old_password="wrong", new_password=NEW_PASSWORD)
        self.post_profile(changer, new_password="weak")
        self.assertTrue(self.opens_gated_json(other))
        self.assertTrue(self.opens_a_gated_page(other))

    def test_profile_save_without_a_new_password_keeps_every_session(self):
        changer, other = self.logged_in_client(), self.logged_in_client()
        self.assertEqual(self.post_profile(changer).status_code, 303)
        self.assertTrue(self.opens_a_gated_page(other))

    def test_password_changed_in_the_database_ends_sessions_too(self):
        client = self.logged_in_client()
        self.userdb.users.update_one(
            {"username": self.username},
            {"$set": {"password": NEW_PASSWORD}},
        )
        self.assertFalse(self.opens_gated_json(client))
        self.assertFalse(self.opens_a_gated_page(client))

    def test_session_from_before_this_check_counts_as_logged_out(self):
        client = self.logged_in_client()
        test_support.set_session(client, {"user": self.username})
        self.assertFalse(self.opens_gated_json(client))
        self.assertFalse(self.opens_a_gated_page(client))

    def test_session_of_a_removed_user_counts_as_logged_out(self):
        client = self.logged_in_client()
        test_support.set_session(client, {"user": "NoSuchSessionUser"})
        self.assertFalse(self.opens_a_gated_page(client))

    def test_cookie_does_not_reveal_the_password(self):
        session = self.session_data(self.logged_in_client())
        self.assertNotIn(self.password, json.dumps(session))


class TestLoginStartsANewSession(SessionTestCase):
    def login_form(self, csrf):
        return {
            "username": self.username,
            "password": self.password,
            "csrf_token": csrf,
        }

    def test_nothing_of_the_anonymous_session_survives(self):
        client = self.anonymous_client()
        test_support.set_session(
            client,
            {
                "csrf_token": "planted",
                "created_at": datetime.now(UTC).isoformat(),
                "flashes": {"": ["planted"]},
                "planted": "planted",
            },
        )
        response = client.post(
            "/login", data=self.login_form("planted"), follow_redirects=False
        )
        self.assertEqual(response.status_code, 302)
        session = self.session_data(client)
        self.assertNotIn("planted", json.dumps(session))
        self.assertEqual(
            session.keys(),
            {"user", SESSION_STAMP_KEY, AUTHENTICATED_AT_KEY, "remember_max_age"},
        )
        self.assertTrue(self.opens_a_gated_page(client))
        self.assertNotEqual(self.session_data(client)["csrf_token"], "planted")

    def test_login_and_signup_forms_from_before_the_login_go_home(self):
        client = self.anonymous_client()
        stale = test_support.extract_csrf_token(client.get("/login").text)
        client.post("/login", data=self.login_form(stale))
        before = self.session_data(client)
        for path in ("/login", "/signup"):
            with self.subTest(path=path):
                form = {**self.login_form(stale), "username": "SomeoneElse"}
                response = client.post(path, data=form, follow_redirects=False)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers["location"], "/tests")
                self.assertEqual(self.session_data(client)["user"], before["user"])

    def test_an_anonymous_login_still_needs_its_token(self):
        client = self.anonymous_client()
        client.get("/login")
        for path in ("/login", "/signup"):
            with self.subTest(path=path):
                response = client.post(path, data=self.login_form("wrong"))
                self.assertEqual(response.status_code, 403)

    def test_a_session_that_ended_does_not_excuse_the_token(self):
        client = self.anonymous_client()
        test_support.set_session(client, {"user": self.username})
        response = client.post("/login", data=self.login_form("wrong"))
        self.assertEqual(response.status_code, 403)

    def test_a_failed_login_writes_one_short_escaped_line(self):
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            self.userdb.authenticate("a\nLogin ok" + "x" * 5000, "wrong")
        self.assertEqual(log.getvalue().count("\n"), 1)
        self.assertIn("'a\\nLogin ok", log.getvalue())
        self.assertLess(len(log.getvalue()), 200)


class TestSessionLifetime(SessionTestCase):
    def client_with(self, **session):
        client = self.anonymous_client()
        test_support.set_session(
            client,
            {
                "user": self.username,
                SESSION_STAMP_KEY: password_stamp(self.username, self.password),
                **session,
            },
        )
        return client

    def assert_open(self, expected, **session):
        client = self.client_with(**session)
        self.assertEqual(self.opens_gated_json(client), expected, session)
        self.assertEqual(self.opens_a_gated_page(client), expected, session)

    def test_a_login_ends_after_its_lifetime(self):
        now = int(time.time())
        remembered = {"remember_max_age": 400 * DAY}
        self.assert_open(True, authenticated_at=now - 30 * DAY + 60)
        self.assert_open(False, authenticated_at=now - 30 * DAY)
        self.assert_open(True, authenticated_at=now - 400 * DAY + 60, **remembered)
        self.assert_open(False, authenticated_at=now - 400 * DAY, **remembered)

    def test_using_a_session_does_not_extend_it(self):
        login_time = int(time.time()) - 30 * DAY + 60
        client = self.client_with(authenticated_at=login_time)
        self.assertTrue(self.opens_a_gated_page(client))
        self.assertEqual(self.session_data(client)[AUTHENTICATED_AT_KEY], login_time)

    def test_a_session_without_a_login_time_counts_as_logged_out(self):
        self.assert_open(False)
        self.assert_open(False, created_at=datetime.now(UTC).isoformat())
        self.assert_open(False, authenticated_at="now")

    def test_a_shorter_setting_ends_the_sessions_that_exist(self):
        login_time = int(time.time()) - 8 * DAY
        settings = "fishtest.http.cookie_session"
        with mock.patch(f"{settings}.SESSION_MAX_AGE_SECONDS", 7 * DAY):
            self.assert_open(False, authenticated_at=login_time)
        with mock.patch(f"{settings}.SESSION_REMEMBER_ME_MAX_AGE_SECONDS", 7 * DAY):
            self.assert_open(
                False, authenticated_at=login_time, remember_max_age=400 * DAY
            )

    def test_the_cookie_lasts_as_long_as_the_login(self):
        client = self.client_with(
            authenticated_at=int(time.time()) - 399 * DAY,
            remember_max_age=400 * DAY,
        )
        cookie = client.get("/tests").headers["set-cookie"]
        max_age = int(cookie.split("Max-Age=")[1].split(";")[0])
        self.assertLessEqual(max_age, DAY)
        self.assertGreater(max_age, DAY - 60)

    def test_login_without_remember_me_sets_a_browser_session_cookie(self):
        client = self.logged_in_client(stay_logged_in="0")
        session = self.session_data(client)
        self.assertNotIn("remember_max_age", session)
        self.assertAlmostEqual(session[AUTHENTICATED_AT_KEY], time.time(), delta=60)
        self.assertNotIn("Max-Age", client.get("/tests").headers["set-cookie"])


class TestSessionSizeLimit(unittest.TestCase):
    def test_trimming_a_large_session_keeps_the_login(self):
        signer = session_signer("test-secret")
        payload = {
            "user": "SomeUser",
            "password_stamp": "a" * 64,
            "authenticated_at": 1,
            "github_stamp": "b" * 64,
            "remember_max_age": 2,
            "padding": "x" * 8000,
        }
        trimmed = _enforce_size_limit(payload, signer)
        del payload["padding"]
        self.assertEqual(trimmed, payload)


if __name__ == "__main__":
    unittest.main()
