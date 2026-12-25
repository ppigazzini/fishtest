# ruff: noqa: ANN201, ANN206, D100, D101, D102, SLF001
import json
import random
import time
import unittest
from unittest import mock

import test_support
from passkey_device import Device
from ui_user_test_case import UiUserTestCase
from webauthn import base64url_to_bytes

from fishtest import passkeys
from fishtest.constants import PASSKEY_CHALLENGES_KEPT, PASSKEYS_MAX
from fishtest.passkeys import PasskeyError, PasskeySite
from fishtest.schemas import passkey_schema

SITE = PasskeySite("site.example", "https://site.example")
ORIGIN = SITE.origin


class TestSite(unittest.TestCase):
    def test_the_address_of_the_site_decides(self):
        for url, site in (
            ("https://site.example", SITE),
            ("https://Site.example/", SITE),
            ("https://site.example:8443", ("site.example", f"{ORIGIN}:8443")),
            ("http://localhost:8000", ("localhost", "http://localhost:8000")),
            ("http://site.example", None),
            ("http://127.0.0.1:8000", None),
            ("", None),
        ):
            with (
                self.subTest(url=url),
                mock.patch.dict("os.environ", {"FISHTEST_URL": url}),
            ):
                self.assertEqual(passkeys.passkey_site(), site)


class PasskeyTestCase(UiUserTestCase):
    username = "TestPasskeyUser"
    other = "TestPasskeyOther"

    def setUp(self):
        self.userdb = self.rundb.userdb
        self.addCleanup(self.clear)
        for username in (self.username, self.other):
            test_support.ensure_active_user(self.userdb, username)
        self.device = Device()
        self.session = {}
        log = mock.patch("builtins.print")
        self.log = log.start()
        self.addCleanup(log.stop)

    def clear(self):
        self.userdb.passkeys.delete_many({})
        self.userdb.users.delete_many({"username": self.other})
        self.userdb.users.update_one(
            {"username": self.username}, {"$set": {"password": self.password}}
        )
        self.userdb.clear_cache()

    def held(self, username=None, site=SITE):
        return self.userdb.get_passkeys(username or self.username, site)

    def options_to_add(self, username=None):
        username = username or self.username
        held = self.held(username)
        return passkeys.options_to_add(self.session, SITE, username, held)

    def made(self, device=None, username=None, **cheat):
        options = self.options_to_add(username)
        answer = (device or self.device).create(options, ORIGIN, **cheat)
        return passkeys.new_passkey(self.session, SITE, answer)

    def add(self, device=None, username=None, **cheat):
        made = self.made(device, username, **cheat)
        error = self.userdb.add_passkey(username or self.username, "My key", made)
        self.assertIsNone(error)
        return self.held(username)[-1]

    def options_to_prove(self, use="login", named=()):
        return passkeys.options_to_prove(self.session, SITE, use, named)

    def prove(self, answer, use="login"):
        pending = passkeys.take_challenge(self.session, use)
        return self.userdb.prove_passkey(SITE, pending, answer)

    def log_in(self, device=None, **cheat):
        answer = (device or self.device).get(self.options_to_prove(), ORIGIN, **cheat)
        user, _ = self.prove(answer)
        return user["username"]

    def assert_refused(self, reason, call, *args, **kwargs):
        with self.assertRaises(PasskeyError) as caught:
            call(*args, **kwargs)
        self.assertEqual(str(caught.exception), reason)


class TestAdd(PasskeyTestCase):
    def test_the_options(self):
        options = json.loads(self.options_to_add())
        self.assertEqual(options["rp"], {"id": "site.example", "name": "fishtest"})
        self.assertEqual(options["user"]["name"], self.username)
        self.assertEqual(len(base64url_to_bytes(options["user"]["id"])), 64)
        self.assertEqual(len(base64url_to_bytes(options["challenge"])), 32)
        algorithms = [param["alg"] for param in options["pubKeyCredParams"]]
        self.assertEqual(algorithms, [-49, -48, -35, -7, -257])
        self.assertEqual(options["attestation"], "none")
        self.assertEqual(options["timeout"], 300_000)
        selection = options["authenticatorSelection"]
        self.assertEqual(selection["residentKey"], "required")
        self.assertEqual(selection["userVerification"], "required")

    def test_each_algorithm_offered(self):
        for algorithm in passkeys.ALGORITHMS.values():
            with self.subTest(algorithm=algorithm):
                device = Device((algorithm,))
                passkey = self.add(device)
                self.assertEqual(passkey["algorithm"], algorithm)
                passkey_schema.validate(passkey)
                self.assertEqual(self.log_in(device), self.username)

    def test_a_device_makes_the_best_it_can(self):
        for algorithms, best in (
            (("RS256", "ES256", "ES384", "ML-DSA-44", "ML-DSA-65"), "ML-DSA-65"),
            (("RS256", "ES256", "ES384"), "ES384"),
            (("RS256", "ES256"), "ES256"),
        ):
            with self.subTest(best=best):
                self.assertEqual(self.made(Device(algorithms))["algorithm"], best)

    def test_an_algorithm_the_site_does_not_offer(self):
        for algorithm in ("ES512", "ML-DSA-87"):
            with self.subTest(algorithm=algorithm):
                self.assert_refused(
                    "InvalidRegistrationResponse", self.made, algorithm=algorithm
                )

    def test_the_passkeys_of_a_user(self):
        first, second = self.add(), self.add(Device(synced=True))
        self.assertEqual(first["user_handle"], second["user_handle"])
        self.assertEqual((first["synced"], second["synced"]), (False, True))
        # A device that holds one of them makes no other.
        excluded = json.loads(self.options_to_add())["excludeCredentials"]
        ids = [passkey["_id"] for passkey in (first, second)]
        self.assertEqual([passkey["id"] for passkey in excluded], ids)
        other = self.add(Device(), self.other)
        self.assertNotEqual(first["user_handle"], other["user_handle"])

    def test_the_passkey_of_another_user(self):
        victim = self.add()
        credential_id = base64url_to_bytes(victim["_id"])
        for username in (self.other, self.username):
            with self.subTest(username=username):
                made = self.made(Device(), username, credential_id=credential_id)
                error = self.userdb.add_passkey(username, "Stolen", made)
                self.assertEqual(error, "Not added: this passkey is in use already.")
                self.assertEqual(self.held(), [victim])
                self.assertEqual(self.held(self.other), [])
        self.assertEqual(self.log_in(), self.username)

    def test_a_user_has_a_few(self):
        for _ in range(PASSKEYS_MAX):
            self.add(Device())
        error = self.userdb.add_passkey(self.username, "One more", self.made(Device()))
        self.assertIn("Remove one first", error)
        self.assertEqual(len(self.held()), PASSKEYS_MAX)

    def test_an_answer_to_something_else(self):
        invalid = "InvalidRegistrationResponse"
        for reason, cheat in (
            (invalid, {"rp_id": "evil.example"}),
            (invalid, {"verified": False}),
            (invalid, {"kind": "webauthn.get"}),
            (invalid, {"challenge": "A" * 43}),
            ("cross-origin", {"crossOrigin": True}),
            ("cross-origin", {"crossOrigin": True, "topOrigin": ORIGIN}),
        ):
            with self.subTest(cheat=cheat):
                self.assert_refused(reason, self.made, **cheat)
        options = self.options_to_add()
        for origin in ("https://evil.example", "http://site.example", f"{ORIGIN}:81"):
            with self.subTest(origin=origin):
                options = self.options_to_add()
                answer = self.device.create(options, origin)
                self.assert_refused(
                    invalid, passkeys.new_passkey, self.session, SITE, answer
                )

    def test_an_id_too_long(self):
        self.add(credential_id=bytes(1023))
        self.assert_refused(
            "credential-id-too-long", self.made, credential_id=bytes(1024)
        )


class TestChallenge(PasskeyTestCase):
    def test_it_is_new_each_time(self):
        seen = {json.loads(self.options_to_prove())["challenge"] for _ in range(9)}
        self.assertEqual(len(seen), 9)

    def test_it_has_one_use(self):
        starts = {
            "add": self.options_to_add,
            "login": self.options_to_prove,
            "confirm": lambda: self.options_to_prove("confirm"),
        }
        for made_for, start in starts.items():
            for use in starts:
                with self.subTest(made_for=made_for, use=use):
                    start()
                    if use == made_for:
                        passkeys.take_challenge(self.session, use)
                    else:
                        self.assert_refused(
                            "no-challenge", passkeys.take_challenge, self.session, use
                        )
                    self.assertEqual(self.session, {})

    def test_it_expires(self):
        self.options_to_prove()
        later = time.time() + passkeys.CHALLENGE_SECONDS
        with mock.patch.object(passkeys.time, "time", return_value=later):
            self.assert_refused(
                "no-challenge", passkeys.take_challenge, self.session, "login"
            )

    def test_it_is_not_written_to_the_database(self):
        before = self.userdb.db.command("serverStatus")["metrics"]["document"]
        for _ in range(50):
            self.options_to_prove()
        after = self.userdb.db.command("serverStatus")["metrics"]["document"]
        self.assertEqual(after["inserted"], before["inserted"])


class TestProof(PasskeyTestCase):
    def test_a_login_names_no_passkey(self):
        self.add()
        options = json.loads(self.options_to_prove())
        self.assertEqual(options["allowCredentials"], [])
        self.assertEqual(options["userVerification"], "required")
        self.assertEqual(options["rpId"], "site.example")

    def test_the_passkey_names_its_user(self):
        device = Device()
        self.add()
        self.add(device, self.other)
        self.assertEqual(self.log_in(), self.username)
        self.assertEqual(self.log_in(device), self.other)

    def test_an_answer_is_used_once(self):
        # A synced device counts nothing, so only the challenge tells.
        for synced in (False, True):
            with self.subTest(synced=synced):
                device = Device(synced=synced)
                self.add(device)
                answer = device.get(self.options_to_prove(), ORIGIN)
                stolen = dict(self.session)
                self.prove(answer)
                for _ in range(2):
                    self.session = dict(stolen)
                    self.assert_refused("used-challenge", self.prove, answer)

    def test_the_used_challenges_are_few(self):
        self.add()
        for _ in range(PASSKEY_CHALLENGES_KEPT + 3):
            self.log_in()
        [passkey] = self.held()
        self.assertEqual(len(passkey["used_challenges"]), PASSKEY_CHALLENGES_KEPT)
        passkey_schema.validate(passkey)

    def test_an_answer_to_something_else(self):
        self.add()
        invalid = "InvalidAuthenticationResponse"
        for reason, cheat in (
            (invalid, {"rp_id": "evil.example"}),
            (invalid, {"verified": False}),
            (invalid, {"kind": "webauthn.create"}),
            (invalid, {"challenge": "A" * 43}),
            (invalid, {"signed_by": Device.new_key("ES256")}),
            ("cross-origin", {"crossOrigin": True}),
            ("user-handle", {"handle": b"x" * 64}),
            ("user-handle", {"handle": None}),
        ):
            with self.subTest(cheat=cheat):
                self.assert_refused(reason, self.log_in, **cheat)
        for origin in ("https://evil.example", "http://site.example"):
            with self.subTest(origin=origin):
                answer = self.device.get(self.options_to_prove(), origin)
                self.assert_refused(invalid, self.prove, answer)
        [passkey] = self.held()
        self.assertNotIn("last_used_at", passkey)

    def test_a_confirmation_can_leave_out_the_user(self):
        passkey = self.add()
        options = self.options_to_prove("confirm", self.held())
        named = [item["id"] for item in json.loads(options)["allowCredentials"]]
        self.assertEqual(named, [passkey["_id"]])
        answer = self.device.get(options, ORIGIN, handle=None)
        self.assertEqual(self.prove(answer, "confirm")[1]["_id"], passkey["_id"])
        options = self.options_to_prove("confirm", self.held())
        answer = self.device.get(options, ORIGIN, handle=b"x" * 64)
        self.assert_refused("user-handle", self.prove, answer, "confirm")

    def test_a_passkey_of_another_site(self):
        # A database copied from another site holds its passkeys.
        self.add()
        self.userdb.passkeys.update_many({}, {"$set": {"rp_id": "copy.example"}})
        self.assertEqual(self.held(), [])
        self.assert_refused("unknown-passkey", self.log_in)

    def test_an_unknown_passkey(self):
        self.made()
        self.assert_refused("unknown-passkey", self.log_in)

    def test_a_count_that_does_not_grow_is_logged(self):
        self.add()
        self.log_in()
        self.log.reset_mock()
        self.log_in()
        self.log.assert_not_called()
        self.device.count = 0
        self.assertEqual(self.log_in(), self.username)
        self.assertIn("without a higher count", str(self.log.call_args))

    def test_a_passkey_does_not_become_a_synced_one(self):
        self.add()
        self.device.synced = True
        self.assert_refused("synced-changed", self.log_in)

    def test_an_altered_answer(self):
        self.add()
        answer = json.loads(self.device.get(self.options_to_prove(), ORIGIN))
        pending = passkeys.take_challenge(self.session, "login")
        choose = random.Random(1)  # noqa: S311
        for field, value in answer["response"].items():
            for _ in range(12):
                spot = choose.randrange(len(value) - 1)
                letter = "B" if value[spot] == "A" else "A"
                altered = value[:spot] + letter + value[spot + 1 :]
                response = {**answer["response"], field: altered}
                with (
                    self.subTest(field=field, spot=spot),
                    self.assertRaises(PasskeyError),
                ):
                    self.userdb.prove_passkey(
                        SITE, pending, json.dumps({**answer, "response": response})
                    )
        self.userdb.prove_passkey(SITE, pending, json.dumps(answer))

    def test_junk_in_place_of_an_answer(self):
        self.add()
        self.options_to_prove()
        pending = passkeys.take_challenge(self.session, "login")
        for junk in ("", "x", "[]", "1", "null", "{}", "\ud800", "[" * 60_000):
            with self.subTest(junk=junk[:9]), self.assertRaises(PasskeyError):
                self.userdb.prove_passkey(SITE, pending, junk)
            self.options_to_add()
            with self.subTest(junk=junk[:9], use="add"):
                self.assertRaises(
                    PasskeyError, passkeys.new_passkey, self.session, SITE, junk
                )
        self.assert_refused("answer-too-long", passkeys.parse_proof, "x" * 65_537)

    def test_the_log_holds_no_answer(self):
        self.add()
        answer = self.device.get(self.options_to_prove(), ORIGIN)
        challenge = self.session[passkeys.CHALLENGE_KEY]["challenge"]
        self.prove(answer)
        self.device.count = 0
        self.log_in()
        text = str(self.log.call_args_list)
        for secret in (challenge, *json.loads(answer)["response"].values()):
            self.assertNotIn(secret, text)


class TestRemoval(PasskeyTestCase):
    def test_a_user_removes_their_own(self):
        passkey = self.add()
        self.assertFalse(self.userdb.remove_passkey(self.other, passkey["_id"]))
        self.assertEqual(self.held(), [passkey])
        self.assertTrue(self.userdb.remove_passkey(self.username, passkey["_id"]))
        self.assertFalse(self.userdb.remove_passkey(self.username, passkey["_id"]))
        self.assert_refused("unknown-passkey", self.log_in)

    def test_a_new_password_ends_them(self):
        def listed():
            self.assertEqual(self.held(), [])

        def used():
            self.assert_refused("unknown-passkey", self.log_in)

        for look in (listed, used):
            with self.subTest(look=look.__name__):
                self.device = Device()
                self.add()
                for password, seen in (("another", look), (self.password, listed)):
                    self.userdb.users.update_one(
                        {"username": self.username}, {"$set": {"password": password}}
                    )
                    seen()
                    self.assertEqual(self.userdb.passkeys.count_documents({}), 0)

    def test_a_removed_user_leaves_none(self):
        self.add(username=self.other)
        user = self.userdb.read_user(self.other)
        self.userdb.remove_user(user, "TestApprover")
        self.assertEqual(self.userdb.passkeys.count_documents({}), 0)

    def test_a_user_deleted_by_hand(self):
        self.add(username=self.other)
        self.userdb.users.delete_one({"username": self.other})
        self.assert_refused("unknown-passkey", self.log_in)
