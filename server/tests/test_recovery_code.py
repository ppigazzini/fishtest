# ruff: noqa: ANN201, ANN206, D100, D101, D102
import re
import threading
import time
from datetime import datetime, timedelta
from unittest import mock

import test_support
from test_confirmation import CONFIRM_FIRST
from test_passkey_pages import OPTIONS, NoPasswordTestCase, PasskeyPageTestCase

from fishtest import passkeys, userdb
from fishtest.constants import APPROVER_RECOVERY_CODE_HOURS
from fishtest.http.cookie_session import AUTHENTICATED_AT_KEY, STRONG_PROOF_AT_KEY
from fishtest.http.settings import (
    CONFIRMATION_SECONDS,
    FAILED_LOGIN_BURST,
    SESSION_REMEMBER_ME_MAX_AGE_SECONDS,
)

URL = "/login/recovery"
WRONG = "Invalid username or recovery code."


class RecoveryMixin:
    def setUp(self):
        super().setUp()
        self.addCleanup(self.userdb.recovery_codes.delete_many, {})
        userdb.failed_logins.clear()
        self.addCleanup(userdb.failed_logins.clear)
        self.visitor = self.new_client()

    def create(self):
        response = self.post("/user", recovery_code="create")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return re.search(r'id="new-recovery-code"[^>]*>([^<]+)<', response.text)[1]

    def code_record(self):
        return self.userdb.recovery_code(self.username)

    def log_in(self, code, client=None, username=None):
        return self.post(
            URL,
            client or self.visitor,
            username=username or self.username,
            recovery_code=code,
        )

    def opens(self, client):
        return client.get("/user").status_code == 200

    def assert_refused(self, response, client=None):
        self.assertEqual(response.status_code, 200)
        self.assertIn(WRONG, response.text)
        self.assertFalse(self.opens(client or self.visitor))


class TestRecoveryCode(RecoveryMixin, PasskeyPageTestCase):
    def test_the_code_is_random_and_shown_once(self):
        first = self.create()
        self.assertRegex(first, r"\A([A-Z2-7]{4}-){5}[A-Z2-7]{4}\Z")
        self.add()
        page = self.page()
        self.assertIn("Replace the recovery code", page)
        self.assertNotIn(first, page)
        self.assertNotIn(first, str(self.userdb.recovery_codes.find_one({})))
        self.assertNotIn(first.replace("-", ""), str(self.session()))
        second = self.create()
        self.assertNotEqual(first, second)
        self.assert_refused(self.log_in(first))
        self.assertEqual(self.log_in(second).headers["location"], "/user")

    def test_an_approver_who_lost_the_passkey_adds_another(self):
        self.add()
        code = self.create()
        self.userdb.users.update_one(
            {"username": self.username}, {"$set": {"groups": ["group:approvers"]}}
        )
        self.userdb.clear_cache()
        self.assertEqual(self.post(OPTIONS, use="add").status_code, 403)
        self.log_in(code)
        self.assertEqual(self.post(OPTIONS, self.visitor, use="add").status_code, 200)

    def test_log_in_once(self):
        code = self.create()
        with mock.patch("builtins.print") as log:
            response = self.log_in(code)
        self.assertEqual(response.headers["location"], "/user")
        text = str(log.call_args_list)
        self.assertIn("method: recovery code", text)
        self.assertNotIn(code, text)
        page = self.page(client=self.visitor)
        self.assertIn("Your recovery code is used up", page)
        # The login is a confirmation, so the user can add another login at once.
        self.assertIn('id="passkey_form"', page)
        self.assertIsNone(self.code_record())
        other = self.new_client()
        self.assert_refused(self.log_in(code, other), other)

    def test_the_login_lasts_an_hour(self):
        self.visitor.cookies.set("login_remember_me", "1")
        response = self.log_in(self.create())
        self.assertIn(
            f"Max-Age={CONFIRMATION_SECONDS};", response.headers["set-cookie"]
        )
        session = self.session(self.visitor)
        old = session[AUTHENTICATED_AT_KEY] - CONFIRMATION_SECONDS
        for login_time, opens in ((old + 60, True), (old, False)):
            with self.subTest(opens=opens):
                client = self.new_client()
                test_support.set_session(
                    client, {**session, AUTHENTICATED_AT_KEY: login_time}
                )
                self.assertIs(self.opens(client), opens)

    def test_two_uses_at_once_give_one_login(self):
        for _ in range(5):
            code = self.create()
            start = threading.Barrier(8)
            results = []

            def use(code=code, start=start, results=results):
                start.wait()
                token = self.userdb.authenticate_recovery_code(
                    self.username, code, "testclient"
                )
                results.append("error" not in token)

            users = [threading.Thread(target=use) for _ in range(8)]
            for thread in users:
                thread.start()
            for thread in users:
                thread.join()
            self.assertEqual(sorted(results), [False] * 7 + [True])
            userdb.failed_logins.clear()

    def test_the_user_can_type_it_another_way(self):
        for change in (
            str.lower,
            lambda code: code.replace("-", ""),
            lambda code: f"  {code.replace('-', ' ')} ",
        ):
            client = self.new_client()
            response = self.log_in(change(self.create()), client)
            self.assertEqual(response.status_code, 303)

    def test_a_wrong_code(self):
        code = self.create()
        wrong = ("A" if code[0] != "A" else "B") + code[1:]
        for guess in ("", "-", wrong, code[:-1], f"{code}A", self.password, "é", "\0"):
            with self.subTest(guess=guess):
                self.assert_refused(self.log_in(guess))
        self.assert_refused(self.log_in(code, username="nobody"))
        self.make_other()
        self.assert_refused(self.log_in(code, username=self.other))
        self.assertIsNotNone(self.code_record())
        self.assertEqual(self.log_in(code).status_code, 303)

    def test_a_user_without_a_code(self):
        for guess in ("", "None"):
            self.assert_refused(self.log_in(guess))

    def test_failures_count_as_failed_logins(self):
        code = self.create()
        for _ in range(FAILED_LOGIN_BURST):
            self.assert_refused(self.log_in("wrong"))
        self.assertIn("Too many failed logins", self.log_in(code).text)
        response = self.post(
            "/login", self.visitor, username=self.username, password=self.password
        )
        self.assertIn("Too many failed logins", response.text)
        self.assertIsNotNone(self.code_record())

    def test_it_refuses_the_users_the_other_logins_refuse(self):
        code = self.create()
        for field, message in (
            ("blocked", "Your account is blocked."),
            ("pending", "Your account is pending approval."),
        ):
            with self.subTest(field=field):
                self.set_user(**{field: True})
                self.assertIn(message, self.log_in(code).text)
                self.assertFalse(self.opens(self.visitor))
                self.set_user(**{field: False})
        self.assertEqual(self.log_in(code).status_code, 303)

    def set_user(self, **fields):
        self.userdb.users.update_one({"username": self.username}, {"$set": fields})
        self.userdb.clear_cache()

    def test_a_session_alone_makes_none(self):
        self.grow_old()
        self.post("/user", recovery_code="create")
        self.assertIn(CONFIRM_FIRST, self.page())
        self.assertIsNone(self.code_record())

    def test_the_page_offers_it_to_who_does_not_type_a_password(self):
        self.assertNotIn('id="recovery-code"', self.page())
        self.add()
        self.assertIn("Create a recovery code", self.page())

    def test_a_block_ends_it(self):
        approver = self.make_other(approver=True)
        self.create()
        url = f"/user/{self.username}"
        self.post(url, approver, user=self.username, blocked="1")
        self.assertIsNone(self.code_record())

    def test_a_password_change_ends_it(self):
        self.create()
        self.post(
            "/user",
            user=self.username,
            old_password=self.password,
            password=self.new_password,
            password2=self.new_password,
        )
        self.assertEqual(self.userdb.recovery_codes.count_documents({}), 0)

    def test_a_password_written_to_the_database_ends_it(self):
        code = self.create()
        self.set_user(password=self.new_password)
        self.assert_refused(self.log_in(code))
        self.assertEqual(self.userdb.recovery_codes.count_documents({}), 0)

    def test_the_removal_of_the_user_ends_it(self):
        self.create()
        self.userdb.forget_logins(self.userdb.read_user(self.username))
        self.assertEqual(self.userdb.recovery_codes.count_documents({}), 0)

    def test_the_page_needs_the_csrf_token(self):
        code = self.create()
        form = {"username": self.username, "recovery_code": code}
        self.assertEqual(self.visitor.post(URL, data=form).status_code, 403)
        self.assertIsNotNone(self.code_record())


class TestApproverLetsUserIn(RecoveryMixin, NoPasswordTestCase):
    def setUp(self):
        super().setUp()
        self.approver = self.make_other(approver=True)
        self.url = f"/user/{self.username}"
        self.addCleanup(self.actions.delete_many, {"user": self.username})
        self.before = self.actions.count_documents({"user": self.username})

    @property
    def actions(self):
        return self.rundb.db["actions"]

    def new_code(self):
        response = self.post(self.url, self.approver, recovery_code="create")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return re.search(r'id="new-recovery-code"[^>]*>([^<]+)<', response.text)

    def test_a_user_comes_back(self):
        self.assertIn("proved to be", self.page(self.url, self.approver))
        with mock.patch("builtins.print") as log:
            code = self.new_code()[1]
        self.assertIn(f"by: {self.other}", str(log.call_args_list))
        self.assertNotIn(code, str(log.call_args_list))
        action = self.actions.find_one({"user": self.username}, sort=[("_id", -1)])
        self.assertEqual(
            (action["action"], action["username"], action["message"]),
            ("accept_user", self.other, "recovery code created"),
        )
        self.assertNotIn(code, self.page(self.url, self.approver))
        self.assertEqual(self.log_in(code).status_code, 303)
        self.assertTrue(self.opens(self.visitor))

    def test_it_ends_after_a_day(self):
        code = self.new_code()[1]
        age = timedelta(hours=APPROVER_RECOVERY_CODE_HOURS)
        now = self.code_record()["created_at"]
        for later, valid in ((age - timedelta(minutes=1), True), (age, False)):
            with (
                self.subTest(later=later),
                mock.patch.object(userdb, "datetime", wraps=datetime) as clock,
            ):
                clock.now.return_value = now + later
                self.assertIs(self.code_record() is not None, valid)
        self.assert_refused(self.log_in(code))

    def test_it_is_no_login_the_user_keeps(self):
        self.new_code()
        page = self.page()
        self.assertIn("so it stays linked", page)
        self.assertIn("You have none.", page)
        self.unlink()
        self.assertTrue(self.linked())

    def test_whom_an_approver_lets_in(self):
        for fields in (
            {"groups": ["group:approvers"]},
            {"blocked": True},
            {"pending": True},
        ):
            with self.subTest(fields=fields):
                query = {"username": self.username}
                before = self.userdb.users.find_one(query)
                self.userdb.users.update_one(query, {"$set": fields})
                self.userdb.clear_cache()
                page = self.page(self.url, self.approver)
                self.assertNotIn('id="recovery-code"', page)
                self.assertIsNone(self.new_code())
                self.assertIsNone(self.code_record())
                self.userdb.users.replace_one(query, before)
                self.userdb.clear_cache()
        actions = self.actions.count_documents({"user": self.username})
        self.assertEqual(actions, self.before)

    def test_who_lets_a_user_in(self):
        self.userdb.users.update_one({"username": self.other}, {"$set": {"groups": []}})
        self.userdb.clear_cache()
        response = self.post(self.url, self.approver, recovery_code="create")
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(self.code_record())

    def test_a_session_alone_lets_nobody_in(self):
        answer = self.device.create(
            self.options(client=self.approver), "https://testserver"
        )
        form = {"passkey": "add", "passkey_name": "Mine", "passkey_answer": answer}
        self.post("/user", self.approver, **form)
        session = self.session(self.approver)
        long_ago = session[AUTHENTICATED_AT_KEY] - CONFIRMATION_SECONDS
        times = {AUTHENTICATED_AT_KEY: long_ago, STRONG_PROOF_AT_KEY: long_ago}
        test_support.set_session(self.approver, {**session, **times})
        response = self.post(self.url, self.approver, recovery_code="create")
        self.assertIn("/login/confirm", response.headers["location"])
        self.assertIsNone(self.code_record())


class TestOnlyWayBack(RecoveryMixin, NoPasswordTestCase):
    def test_a_user_who_lost_everything(self):
        code = self.create()
        with mock.patch.dict("os.environ", {"FISHTEST_GITHUB_CLIENT_ID": ""}):
            self.assertEqual(self.log_in(code).status_code, 303)
            self.assertTrue(self.opens(self.visitor))
        session = self.session(self.visitor)
        self.assertLess(
            session["remember_max_age"], SESSION_REMEMBER_ME_MAX_AGE_SECONDS
        )

    def test_the_code_lets_the_user_replace_a_dead_github_account(self):
        self.assertIn("so it stays linked", self.page())
        code = self.create()
        page = self.page()
        self.assertNotIn("so it stays linked", page)
        self.assertIn("You log in with your recovery code", page)
        self.log_in(code)
        # The code is used up, and a new one opens the way again.
        self.client = self.visitor
        self.unlink()
        self.assertTrue(self.linked())
        self.create()
        self.unlink()
        self.assertFalse(self.linked())
        self.link()
        self.assertTrue(self.linked())

    def test_the_code_of_a_passkey_user(self):
        passkey = self.add()
        self.unlink()
        self.remove(passkey)
        self.assertEqual(self.held(), [passkey])
        self.create()
        self.remove(passkey)
        self.assertEqual(self.held(), [])

    def test_a_site_without_passkeys(self):
        with mock.patch.object(passkeys, "public_url", return_value=None):
            self.assertIn('id="recovery-code"', self.page())
            self.assertEqual(self.log_in(self.create()).status_code, 303)
        self.assertLessEqual(
            self.session(self.visitor)["authenticated_at"], time.time()
        )
