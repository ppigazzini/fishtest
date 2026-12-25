# ruff: noqa: ANN201, ANN206, D100, D101, D102
import json
import time
from unittest import mock

import test_support
from passkey_device import Device
from test_confirmation import CONFIRM_FIRST, ConfirmationTestCase, confirm_url

from fishtest import passkeys
from fishtest.http.cookie_session import (
    AUTHENTICATED_AT_KEY,
    CONFIRMED_AT_KEY,
    GITHUB_STAMP_KEY,
    PASSKEY_STAMP_KEY,
    SESSION_STAMP_KEY,
    STRONG_PROOF_AT_KEY,
    password_stamp,
)
from fishtest.http.settings import (
    CONFIRMATION_SECONDS,
    SESSION_REMEMBER_ME_MAX_AGE_SECONDS,
)
from fishtest.passkeys import PasskeySite

SITE = PasskeySite("testserver", "https://testserver")
OPTIONS = "/login/passkey/options"


class PasskeyPageTestCase(ConfirmationTestCase):
    def setUp(self):
        super().setUp()
        address = mock.patch.object(
            passkeys, "public_url", return_value="https://testserver"
        )
        address.start()
        self.addCleanup(address.stop)
        self.device = Device()

    def clear(self):
        self.userdb.passkeys.delete_many({})
        super().clear()

    def held(self, username=None):
        return self.userdb.get_passkeys(username or self.username, SITE)

    def make_other(self, *, approver=False):
        """Log another user in, an approver with the proof an approver gives."""
        client = super().make_other(approver=approver)
        if approver:
            proof = {STRONG_PROOF_AT_KEY: int(time.time())}
            test_support.set_session(client, {**self.session(client), **proof})
        return client

    def options(self, use="add", client=None):
        response = self.post(OPTIONS, client, use=use)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "application/json")
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.text

    def answer_to_add(self, device=None, **cheat):
        return (device or self.device).create(self.options(), SITE.origin, **cheat)

    def send(self, answer, name="My phone"):
        form = {"passkey": "add", "passkey_name": name, "passkey_answer": answer}
        return self.post("/user", **form)

    def add(self, device=None, name="My phone"):
        response = self.send(self.answer_to_add(device), name)
        self.assertEqual(response.headers["location"], "/user")
        return self.held()[-1]


class TestAccountPage(PasskeyPageTestCase):
    def test_add_and_remove(self):
        self.assertIn("No passkey.", self.page())
        self.add()
        page = self.page()
        self.assertIn("My phone", page)
        self.assertIn("Not used yet.", page)
        self.assertNotIn("Synced", page)
        passkey = self.add(Device(synced=True), name="<b>Cloud</b>")
        page = self.page()
        self.assertIn("&lt;b&gt;Cloud&lt;/b&gt;", page)
        self.assertIn("Synced", page)
        self.post("/user", passkey="remove", passkey_id=passkey["_id"])
        self.assertEqual([held["name"] for held in self.held()], ["My phone"])

    def test_a_session_alone_adds_and_removes_nothing(self):
        answer = self.answer_to_add()
        pending = {passkeys.CHALLENGE_KEY: self.session()[passkeys.CHALLENGE_KEY]}
        self.grow_old(**pending)
        self.assertEqual(self.post(OPTIONS, use="add").status_code, 403)
        self.send(answer)
        self.assertIn(CONFIRM_FIRST, self.page())
        self.assertEqual(self.held(), [])

        test_support.authenticate_client(self.client, username=self.username)
        passkey = self.add()
        self.grow_old()
        self.post("/user", passkey="remove", passkey_id=passkey["_id"])
        self.assertEqual(self.held(), [passkey])
        page = self.page()
        self.assertIn("My phone", page)
        self.assertNotIn('id="passkey_form"', page)
        self.assertNotIn('value="remove"', page)
        self.assertIn("to change the passkeys", " ".join(page.split()))

    def test_the_options_need_a_login_and_the_csrf_token(self):
        self.assertEqual(self.client.post(OPTIONS).status_code, 403)
        response = self.post(OPTIONS, self.new_client(), use="add")
        self.assertEqual(response.status_code, 403)

    def test_an_answer_is_used_once(self):
        answer = self.answer_to_add()
        self.send(answer)
        [passkey] = self.held()
        self.userdb.remove_passkey(self.username, passkey["_id"])
        with self.assertLogs("fishtest.views", "WARNING") as log:
            self.send(answer)
        self.assertIn("reason: no-challenge", log.output[0])
        self.assertIn("The passkey was not added. Try again.", self.page())
        self.assertEqual(self.held(), [])

    def test_the_request_names_no_other_user(self):
        other = self.make_other()
        test_support.set_session(
            other, {**self.session(other), CONFIRMED_AT_KEY: int(time.time())}
        )
        answer = self.answer_to_add()
        form = {"passkey": "add", "passkey_name": "x", "passkey_answer": answer}
        more = {"user": self.other, "username": self.other, "user_id": self.other}
        self.post(f"/user/{self.other}", **form, **more)
        self.assertEqual(self.held(self.other), [])
        self.post("/user", **form, **more)
        self.assertEqual((len(self.held()), self.held(self.other)), (1, []))
        # Nor does a removal reach the passkey of another user.
        [passkey] = self.held()
        remove = {"passkey": "remove", "passkey_id": passkey["_id"]}
        self.post("/user", other, **remove)
        self.assertEqual(len(self.held()), 1)

    def test_a_name(self):
        for name in ("", "   ", "x" * 51, "a\nb", "a\x00b"):
            with self.subTest(name=name):
                self.send(self.answer_to_add(), name)
                self.assertIn("Name the passkey with 1 to 50", self.page())
        self.assertEqual(self.held(), [])
        self.assertEqual(self.add(name=f" {'é' * 50} ")["name"], "é" * 50)

    def test_the_header_of_a_request_chooses_no_site(self):
        for host in ("evil.example", "testserver.evil.example", "testserver:81"):
            with self.subTest(host=host):
                csrf = test_support.extract_csrf_token(self.page("/rate_limits"))
                response = self.client.post(
                    OPTIONS,
                    data={"csrf_token": csrf, "use": "add"},
                    headers={"Host": host},
                )
                self.assertEqual(response.status_code, 404)
        csrf = test_support.extract_csrf_token(self.page("/rate_limits"))
        response = self.client.post(
            OPTIONS,
            data={"csrf_token": csrf, "use": "add"},
            headers={"Origin": "https://evil.example"},
        )
        answer = Device().create(response.text, "https://evil.example")
        self.send(answer)
        self.assertEqual(self.held(), [])

    def test_a_site_without_passkeys(self):
        self.add()
        with mock.patch.object(passkeys, "public_url", return_value=None):
            self.assertNotIn('id="passkeys"', self.page())
            self.assertEqual(self.post(OPTIONS, use="add").status_code, 404)
            self.assertEqual(self.send("{}").status_code, 404)
            self.assertEqual(self.client.get("/user").status_code, 200)

    def test_a_password_change_ends_them(self):
        self.add()
        self.post(
            "/user",
            user=self.username,
            old_password=self.password,
            password=self.new_password,
            password2=self.new_password,
        )
        self.assertIn("Passkeys removed", self.page())
        self.assertEqual(self.userdb.passkeys.count_documents({}), 0)

    def test_an_approver_sees_them_and_a_block_ends_them(self):
        approver = self.make_other(approver=True)
        url = f"/user/{self.username}"
        self.assertNotIn('id="passkeys"', self.page(url, approver))
        passkey = self.add()
        page = self.page(url, approver)
        self.assertIn("My phone", page)
        self.assertNotIn(passkey["_id"], page)
        self.assertNotIn('id="passkey_form"', page)
        with mock.patch("builtins.print") as log:
            self.post(url, approver, user=self.username, blocked="1")
        self.assertIn(f"by: {self.other}", str(log.call_args_list))
        self.assertEqual(self.userdb.passkeys.count_documents({}), 0)

    def test_the_session_cookie_has_room(self):
        self.link()
        flows = [self.begin() for _ in range(3)]
        self.assertEqual(len(flows), 3)
        json.loads(self.options())
        session = self.session()
        self.assertEqual(len(session["github_flows"]), 3)
        self.assertIn(passkeys.CHALLENGE_KEY, session)


class NoPasswordTestCase(PasskeyPageTestCase):
    """A user without a password, as one registered with GitHub."""

    def setUp(self):
        super().setUp()
        self.userdb.users.update_one(
            {"username": self.username}, {"$unset": {"password": ""}}
        )
        self.userdb.clear_cache()
        self.begin_session()
        self.link()

    def begin_session(self, *, age=0):
        """Give the client a session of the user, whose password is none."""
        self.client = self.new_client()
        test_support.set_session(
            self.client,
            {
                "user": self.username,
                SESSION_STAMP_KEY: password_stamp(self.username, ""),
                AUTHENTICATED_AT_KEY: int(time.time()) - age,
            },
        )

    def linked(self):
        return self.userdb.github_link(self.username) is not None

    def unlink(self):
        return self.post("/user", github="unlink", github_login="octocat")

    def remove(self, passkey):
        return self.post("/user", passkey="remove", passkey_id=passkey["_id"])


class TestOnlyLogin(NoPasswordTestCase):
    def test_a_passkey_replaces_the_github_account(self):
        self.unlink()
        self.assertTrue(self.linked())
        self.assertIn("so it stays linked", self.page())
        self.add()
        page = self.page()
        self.assertNotIn("so it stays linked", page)
        self.assertIn("You log in with your passkey", page)
        self.unlink()
        self.assertFalse(self.linked())
        self.assertIn("It is the only login of the account, so it stays.", self.page())
        # The device alone confirms, and the user can link another account.
        self.begin_session(age=CONFIRMATION_SECONDS)
        answer = self.device.get(self.options("confirm"), SITE.origin)
        self.post("/login/confirm", passkey_answer=answer)
        self.link()
        self.assertTrue(self.linked())

    def test_the_only_passkey_stays(self):
        first = self.add()
        self.unlink()
        self.remove(first)
        self.assertEqual(self.held(), [first])
        self.assertIn("no other login than this passkey", self.page())
        second = self.add(Device(), name="Second")
        self.assertNotIn("so it stays", self.page())
        self.remove(first)
        self.assertEqual(self.held(), [second])
        self.remove(second)
        self.assertEqual(self.held(), [second])

    def test_a_login_that_is_off_does_not_count(self):
        passkey = self.add()
        with mock.patch.dict("os.environ", {"FISHTEST_GITHUB_CLIENT_ID": ""}):
            self.remove(passkey)
            self.assertEqual(self.held(), [passkey])
        with mock.patch.object(passkeys, "public_url", return_value=None):
            self.unlink()
            self.assertTrue(self.linked())

    def test_the_page_of_the_proofs_asks_for_no_password(self):
        self.add()
        self.unlink()
        self.begin_session(age=CONFIRMATION_SECONDS)
        page = self.page("/login/confirm")
        self.assertIn("Confirm with a passkey", page)
        self.assertNotIn('type="password"', page)
        for password in ("", "None", self.password):
            with self.subTest(password=password):
                response = self.post("/login/confirm", password=password)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(CONFIRMED_AT_KEY, self.session())

    def test_an_approver_leaves_one_login(self):
        approver = self.make_other(approver=True)
        url = f"/user/{self.username}"
        self.add()
        for blocked in ("1", "0"):
            self.post(url, approver, user=self.username, blocked=blocked)
        self.assertEqual((self.held(), self.linked()), ([], True))
        self.begin_session()
        passkey = self.add()
        self.post(url, approver, github="remove", github_login="octocat")
        self.assertFalse(self.linked())
        for blocked in ("1", "0"):
            self.post(url, approver, user=self.username, blocked=blocked)
        self.assertEqual(self.held(), [passkey])


class TestConfirmation(PasskeyPageTestCase):
    def setUp(self):
        super().setUp()
        self.passkey = self.add()
        self.grow_old()

    def answer(self, device=None, **cheat):
        options = self.options("confirm")
        return (device or self.device).get(options, SITE.origin, **cheat)

    def prove(self, answer, client=None):
        return self.post("/login/confirm", client, passkey_answer=answer)

    def assert_refused(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertIn("The passkey was not accepted. Try again.", response.text)
        self.assertNotIn(CONFIRMED_AT_KEY, self.session())

    def test_confirm(self):
        page = self.page()
        self.assertIn('id="confirm_form" action="/login/confirm" method="GET"', page)
        self.assertIn("Confirm that it is you to change the passkeys", page)
        with mock.patch("builtins.print") as log:
            response = self.prove(self.answer())
        self.assertEqual(response.headers["location"], "/user")
        self.assertIn("method: passkey (confirmation)", str(log.call_args_list))
        self.assertIn('id="passkey_form"', self.page())

    def test_the_options_name_the_passkeys_of_the_user_alone(self):
        other = self.make_other()
        self.assertEqual(self.post(OPTIONS, other, use="confirm").status_code, 403)
        allowed = json.loads(self.options("confirm"))["allowCredentials"]
        self.assertEqual([key["id"] for key in allowed], [self.passkey["_id"]])

    def test_a_visitor_gets_no_options(self):
        response = self.post(OPTIONS, self.new_client(), use="confirm")
        self.assertEqual(response.status_code, 403)

    def test_an_unknown_use_gets_no_options(self):
        for use in ("", "x", "Login"):
            with self.subTest(use=use):
                self.assertEqual(self.post(OPTIONS, use=use).status_code, 403)

    def test_the_passkey_of_another_user(self):
        self.make_other()
        device = Device()
        made = device.create(
            passkeys.options_to_add(session := {}, SITE, self.other, ()), SITE.origin
        )
        self.userdb.add_passkey(
            self.other, "Theirs", passkeys.new_passkey(session, SITE, made)
        )
        [before] = self.held(self.other)
        with self.assertLogs("fishtest.views", "WARNING") as log:
            self.assert_refused(self.prove(self.answer(device)))
        self.assertIn("reason: passkey-of-another-user", log.output[0])
        self.assertEqual(self.held(self.other), [before])

    def test_an_answer_that_proves_nothing(self):
        for cheat in ({"verified": False}, {"signed_by": Device.new_key("ES256")}):
            with self.subTest(cheat=cheat):
                self.assert_refused(self.prove(self.answer(**cheat)))
        # A login's challenge is no confirmation, and the reverse.
        login = self.device.get(self.options("login"), SITE.origin)
        self.assert_refused(self.prove(login))
        answer = self.answer()
        visitor = self.new_client()
        test_support.set_session(
            visitor,
            {passkeys.CHALLENGE_KEY: self.session()[passkeys.CHALLENGE_KEY]},
        )
        response = self.post("/login", visitor, passkey_answer=answer)
        self.assertIn("The passkey was not accepted.", response.text)

    def test_an_answer_is_used_once(self):
        answer = self.answer()
        copy = self.session()
        self.prove(answer)
        test_support.set_session(self.client, copy)
        self.assert_refused(self.prove(answer))

    def test_the_other_proof_stays(self):
        page = self.page("/login/confirm")
        self.assertIn("Confirm with a passkey", page)
        self.assertIn("Confirm with your password", page)
        response = self.post("/login/confirm", password=self.password)
        self.assertEqual(response.headers["location"], "/user")
        self.link()
        self.grow_old()
        page = self.page("/login/confirm")
        self.assertIn("Confirm with a passkey", page)
        self.assertIn("Confirm with GitHub", page)
        self.assertNotIn("Confirm with your password", page)
        response = self.post("/login/confirm")
        self.assertIn("github.com/login/oauth/authorize", response.headers["location"])

    def test_a_site_without_passkeys(self):
        answer = self.answer()
        with mock.patch.object(passkeys, "public_url", return_value=None):
            page = self.page("/login/confirm")
            self.assertNotIn("Confirm with a passkey", page)
            self.assertIn("Confirm with your password", page)
            self.assertEqual(self.prove(answer).status_code, 404)


class TestApprover(PasskeyPageTestCase):
    """Only a passkey proves who an approver is."""

    run_id = "0123456789abcdef01234567"
    run_page = f"/tests/view/{run_id}"

    def setUp(self):
        super().setUp()
        self.userdb.users.update_one(
            {"username": self.username}, {"$set": {"groups": ["group:approvers"]}}
        )
        self.userdb.clear_cache()
        approve = mock.patch.object(
            self.rundb, "approve_run", return_value=(None, "Run seen")
        )
        self.approve_run = approve.start()
        self.addCleanup(approve.stop)

    def approve(self, client=None, **more):
        return self.post(
            "/tests/approve", client, **{"run-id": self.run_id}, **more
        ).headers["location"]

    def assert_approves(self, client=None):
        self.approve_run.reset_mock()
        self.approve(client)
        self.approve_run.assert_called_once()

    def assert_asks(self, client=None):
        self.assertEqual(self.approve(client), confirm_url(self.run_page))
        self.approve_run.assert_not_called()

    def prove(self, page="/user"):
        answer = self.device.get(self.options("confirm"), SITE.origin)
        return self.post(confirm_url(page), passkey_answer=answer)

    def test_the_first_passkey_comes_first(self):
        # The login is minutes old, and by password.
        self.assertEqual(self.approve(), "/user")
        self.assertIn("Approvers confirm with a passkey. Add one", self.page())
        self.approve_run.assert_not_called()
        self.add()
        self.assert_asks()
        self.assertEqual(self.prove(self.run_page).headers["location"], self.run_page)
        self.assert_approves()

    def test_no_other_proof_is_offered_or_taken(self):
        self.link()
        self.add()
        for linked in (True, False):
            with self.subTest(linked=linked):
                if not linked:
                    self.userdb.github_links.delete_many({})
                text = self.page(confirm_url(self.run_page))
                self.assertIn('id="passkey_confirm_form"', text)
                self.assertNotIn('name="password"', text)
                self.assertNotIn("Confirm with GitHub", text)
                response = self.post(confirm_url(self.run_page), password=self.password)
                self.assertEqual(response.status_code, 200)
                self.assert_asks()

    def test_a_confirmation_of_another_kind_is_none(self):
        self.add()
        now = int(time.time())
        self.grow_old(**{AUTHENTICATED_AT_KEY: now, CONFIRMED_AT_KEY: now})
        self.assert_asks()

    def test_a_password_that_confirms_is_no_proof_of_an_approver(self):
        self.grow_old()
        self.post(confirm_url("/user"), password=self.password)
        self.assertIn('id="passkey_form"', self.page())
        self.assertEqual(self.approve(), "/user")
        self.add()
        self.assert_asks()

    def test_the_proof_lasts_as_long_as_the_others(self):
        self.add()
        now = int(time.time())
        self.grow_old(**{STRONG_PROOF_AT_KEY: now - CONFIRMATION_SECONDS + 60})
        self.assert_approves()
        self.approve_run.reset_mock()
        self.grow_old(**{STRONG_PROOF_AT_KEY: now - CONFIRMATION_SECONDS})
        self.assert_asks()

    def test_a_login_with_a_passkey_is_a_proof(self):
        self.add()
        visitor = self.new_client()
        answer = self.device.get(self.options("login", visitor), SITE.origin)
        self.post("/login", visitor, passkey_answer=answer)
        self.assert_approves(visitor)

    def test_the_password_is_no_way_around_the_passkey(self):
        """Whoever has the password alone gains no passkey, token or code."""
        self.link()
        passkey = self.add()
        before = self.state()
        changes = [
            *self.changes(),
            (
                "password",
                "/user",
                {
                    "user": self.username,
                    "old_password": self.password,
                    "password": "Another-pass-2x",
                    "password2": "Another-pass-2x",
                },
            ),
        ]
        for name, url, form in changes:
            with self.subTest(change=name):
                now = int(time.time())
                pending = self.pending_link() if "github_id" in form else {}
                self.grow_old(**{AUTHENTICATED_AT_KEY: now, **pending})
                self.assertEqual(self.post(url, **form).headers["location"], "/user")
                self.assertIn(CONFIRM_FIRST, self.page())
        self.assertEqual(self.post(OPTIONS, use="add").status_code, 403)
        self.assertEqual(self.state(), before)
        self.assertEqual([key["_id"] for key in self.held()], [passkey["_id"]])
        self.assertIsNone(self.userdb.recovery_code(self.username))

    def test_a_change_of_another_account(self):
        other = self.make_other()
        self.add()
        url = f"/user/{self.other}"
        form = {"user": self.other, "blocked": "1"}

        def blocked():
            return self.userdb.users.find_one({"username": self.other})["blocked"]

        self.assertEqual(self.post(url, **form).headers["location"], confirm_url(url))
        self.assertFalse(blocked())
        self.prove(url)
        self.post(url, **form)
        self.assertTrue(blocked())
        self.assertNotEqual(other.get("/user").status_code, 200)

    def test_the_header_of_a_request_does_not_turn_it_off(self):
        self.add()
        csrf_token = test_support.extract_csrf_token(self.page())
        headers = {"host": "other.example"}
        response = self.client.post(
            "/tests/approve",
            data={"run-id": self.run_id, "csrf_token": csrf_token},
            headers=headers,
            follow_redirects=False,
        )
        self.approve_run.assert_not_called()
        self.assertEqual(response.headers["location"], confirm_url(self.run_page))
        response = self.client.get(
            confirm_url(self.run_page), headers=headers, follow_redirects=False
        )
        self.assertEqual(response.headers["location"], f"{SITE.origin}/user")

    def test_the_setting(self):
        for value, needed in (("", True), ("1", True), ("no", True), ("0", False)):
            environment = {"FISHTEST_APPROVER_PASSKEY": value}
            with (
                self.subTest(value=value),
                mock.patch.dict("os.environ", environment),
            ):
                self.approve_run.reset_mock()
                self.approve()
                self.assertEqual(self.approve_run.called, not needed)

    def test_off_an_approver_confirms_as_any_user(self):
        self.add()
        self.grow_old()
        with mock.patch.dict("os.environ", {"FISHTEST_APPROVER_PASSKEY": "0"}):
            self.assert_asks()
            self.assertIn('name="password"', self.page(confirm_url(self.run_page)))
            self.post(confirm_url(self.run_page), password=self.password)
            self.assert_approves()

    def test_a_site_without_passkeys_does_not_ask_for_one(self):
        with mock.patch.object(passkeys, "public_url", return_value=None):
            self.assert_approves()

    def test_a_user_who_is_no_approver_confirms_as_before(self):
        self.add()
        self.userdb.users.update_one(
            {"username": self.username}, {"$set": {"groups": []}}
        )
        self.userdb.clear_cache()
        self.assertIn('id="passkey_form"', self.page())


class TestLogin(PasskeyPageTestCase):
    def setUp(self):
        super().setUp()
        self.passkey = self.add()
        self.visitor = self.new_client()

    def answer(self, client=None, device=None, **cheat):
        options = self.options("login", client or self.visitor)
        return (device or self.device).get(options, SITE.origin, **cheat)

    def log_in(self, client=None, url="/login", **form):
        client = client or self.visitor
        answer = form.pop("passkey_answer", None) or self.answer(client)
        return self.post(url, client, passkey_answer=answer, **form)

    def user_of(self, client):
        """Return who the page of the account shows to a client, or None."""
        response = client.get("/user")
        self.assertIn(response.status_code, (200, 302))
        return self.session(client).get("user")

    def assert_refused(self, response, client=None):
        self.assertEqual(response.status_code, 200)
        self.assertIn("The passkey was not accepted.", response.text)
        self.assertIsNone(self.user_of(client or self.visitor))

    def replay(self, session):
        client = self.new_client()
        test_support.set_session(client, session)
        return self.user_of(client)

    def test_log_in(self):
        self.assertIn('data-passkey="login"', self.page("/login", self.visitor))
        with mock.patch("builtins.print") as log:
            response = self.log_in()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/")
        self.assertEqual(self.user_of(self.visitor), self.username)
        text = str(log.call_args_list)
        self.assertIn(f"Login of user: {self.username}, method: passkey", text)
        self.assertIn("Last used: ", self.page())

    def test_the_session_is_new_and_a_confirmation(self):
        self.page("/login", self.visitor)
        before = self.session(self.visitor)
        self.log_in()
        session = self.session(self.visitor)
        self.assertNotIn(passkeys.CHALLENGE_KEY, session)
        self.assertNotIn(self.passkey["_id"], json.dumps(session))
        page = self.page(client=self.visitor)
        self.assertIn('id="api_token_form"', page)
        after = self.session(self.visitor)
        self.assertNotEqual(after["csrf_token"], before["csrf_token"])

    def test_the_login_leads_to_the_page_asked_for(self):
        for page, location in (
            ("/tests/run", "/tests/run"),
            ("https://evil.example/", "/"),
        ):
            with self.subTest(page=page):
                client = self.new_client()
                response = self.log_in(client, url=f"/login?next={page}")
                self.assertEqual(response.headers["location"], location)

    def test_remember_me_of_the_login_page(self):
        for choice, lifetime in (("1", SESSION_REMEMBER_ME_MAX_AGE_SECONDS), ("0", 0)):
            with self.subTest(choice=choice):
                client = self.new_client()
                client.cookies.set("login_remember_me", choice)
                cookie = self.log_in(client).headers["set-cookie"]
                self.assertEqual(f"Max-Age={lifetime}" in cookie, bool(lifetime))
                self.assertEqual("Max-Age" in cookie, bool(lifetime))

    def test_an_answer_that_proves_nothing(self):
        for cheat in (
            {"verified": False},
            {"signed_by": Device.new_key("ES256")},
            {"rp_id": "evil.example"},
            {"crossOrigin": True},
        ):
            with self.subTest(cheat=cheat):
                answer = self.answer(**cheat)
                self.assert_refused(self.log_in(passkey_answer=answer))
        for answer in ("x", "{}", "[]"):
            with self.subTest(answer=answer):
                self.options("login", self.visitor)
                self.assert_refused(self.log_in(passkey_answer=answer))

    def test_an_answer_is_used_once(self):
        answer = self.answer()
        copy = self.new_client()
        test_support.set_session(copy, self.session(self.visitor))
        self.assertEqual(self.log_in(passkey_answer=answer).status_code, 302)
        with mock.patch("builtins.print") as log:
            self.assert_refused(self.log_in(copy, passkey_answer=answer), copy)
        self.assertIn("(passkey: used-challenge)", str(log.call_args_list))

    def test_a_challenge_for_something_else(self):
        # The page of a logged-in user gives one to add a passkey.
        challenge = json.loads(self.options("add"))["challenge"]
        test_support.set_session(
            self.visitor,
            {passkeys.CHALLENGE_KEY: self.session()[passkeys.CHALLENGE_KEY]},
        )
        options = json.dumps({"rpId": SITE.rp_id, "challenge": challenge})
        answer = self.device.get(options, SITE.origin)
        self.assert_refused(self.log_in(passkey_answer=answer))

    def test_a_refusal_is_logged_without_the_answer(self):
        answer = self.answer(signed_by=Device.new_key("ES256"))
        challenge = self.session(self.visitor)[passkeys.CHALLENGE_KEY]["challenge"]
        with mock.patch("builtins.print") as log:
            self.log_in(passkey_answer=answer)
        text = str(log.call_args_list)
        self.assertIn("Login failed (passkey: InvalidAuthentication", text)
        self.assertIn("from: testclient", text)
        for secret in (challenge, *json.loads(answer)["response"].values()):
            self.assertNotIn(secret, text)

    def test_it_refuses_the_users_the_other_logins_refuse(self):
        for field, message in (
            ("blocked", "Your account is blocked."),
            ("pending", "Your account is pending approval."),
        ):
            with self.subTest(field=field):
                self.set_user(**{field: True})
                self.assertIn(message, self.log_in().text)
                self.assertIsNone(self.user_of(self.visitor))
                self.set_user(**{field: False})

    def set_user(self, **fields):
        self.userdb.users.update_one({"username": self.username}, {"$set": fields})
        self.userdb.clear_cache()

    def test_the_end_of_the_passkey_ends_its_sessions(self):
        self.log_in()
        session = self.session(self.visitor)
        other = self.add(Device(), name="Another")
        self.userdb.remove_passkey(self.username, other["_id"])
        self.assertEqual(self.replay(session), self.username)
        self.userdb.remove_passkey(self.username, self.passkey["_id"])
        self.assertIsNone(self.replay(session))
        self.add(Device())
        self.assertIsNone(self.replay(session))
        # The session of the password goes on.
        self.assertEqual(self.user_of(self.client), self.username)

    def test_a_forged_stamp(self):
        self.log_in()
        session = self.session(self.visitor)
        other = self.make_other()
        self.assertEqual(self.replay(session), self.username)
        for stamp in ("", "0" * 64, None, 1, "é"):
            with self.subTest(stamp=stamp):
                forged = {**session, PASSKEY_STAMP_KEY: stamp}
                self.assertIsNone(self.replay(forged))
        stamp = session[PASSKEY_STAMP_KEY]
        self.assertIsNone(
            self.replay({**self.session(other), PASSKEY_STAMP_KEY: stamp})
        )

    def test_a_session_too_large_keeps_its_stamp(self):
        self.log_in()
        session = self.session(self.visitor)
        test_support.set_session(self.visitor, {**session, "junk": "x" * 5000})
        self.visitor.get("/rate_limits")
        shrunk = self.session(self.visitor)
        self.assertNotIn("junk", shrunk)
        self.assertEqual(shrunk[PASSKEY_STAMP_KEY], session[PASSKEY_STAMP_KEY])

    def test_a_password_change_ends_them_but_the_one_that_made_it(self):
        self.log_in()
        session = self.session(self.visitor)
        self.post(
            "/user",
            self.visitor,
            user=self.username,
            old_password=self.password,
            password=self.new_password,
            password2=self.new_password,
        )
        self.assertEqual(self.user_of(self.visitor), self.username)
        self.assertNotIn(PASSKEY_STAMP_KEY, self.session(self.visitor))
        self.assertIsNone(self.replay(session))

    def test_it_lasts_as_long_as_the_other_logins(self):
        self.log_in()
        session = self.session(self.visitor)
        old = session[AUTHENTICATED_AT_KEY] - SESSION_REMEMBER_ME_MAX_AGE_SECONDS
        fresh = {**session, AUTHENTICATED_AT_KEY: old + 60}
        self.assertEqual(self.replay(fresh), self.username)
        self.assertIsNone(self.replay({**session, AUTHENTICATED_AT_KEY: old}))

    def test_it_needs_no_github(self):
        self.link()
        with mock.patch.dict("os.environ", {"FISHTEST_GITHUB_CLIENT_ID": ""}):
            self.log_in()
            self.assertEqual(self.user_of(self.visitor), self.username)
        self.assertNotIn(GITHUB_STAMP_KEY, self.session(self.visitor))

    def test_a_user_who_is_logged_in_goes_home(self):
        response = self.post("/login", self.client, passkey_answer="x")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.user_of(self.client), self.username)

    def test_the_page_needs_the_csrf_token(self):
        answer = self.answer()
        response = self.visitor.post("/login", data={"passkey_answer": answer})
        self.assertEqual(response.status_code, 403)

    def test_a_site_without_passkeys_has_no_button(self):
        answer = self.answer()
        with mock.patch.object(passkeys, "public_url", return_value=None):
            self.assertNotIn("passkey_login_form", self.page("/login", self.visitor))
            response = self.log_in(passkey_answer=answer)
            self.assertEqual(response.status_code, 404)

    def test_the_options_tell_a_stranger_nothing(self):
        first = json.loads(self.options("login", self.visitor))
        self.userdb.passkeys.delete_many({})
        second = json.loads(self.options("login", self.visitor))
        self.assertEqual({**first, "challenge": 0}, {**second, "challenge": 0})
        self.assertNotIn(self.passkey["_id"], json.dumps(first))
