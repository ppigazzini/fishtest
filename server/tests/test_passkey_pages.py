# ruff: noqa: ANN201, ANN206, D100, D101, D102
import json
import time
from unittest import mock

import test_support
from passkey_device import Device
from test_confirmation import CONFIRM_FIRST, ConfirmationTestCase

from fishtest import passkeys
from fishtest.http.cookie_session import CONFIRMED_AT_KEY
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
