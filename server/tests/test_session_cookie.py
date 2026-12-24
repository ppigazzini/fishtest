# ruff: noqa: ANN201, ANN206, D100, D101, D102, S105, S106
import hashlib
import hmac
import unittest
from unittest import mock

import itsdangerous
import test_support
from ui_user_test_case import UiUserTestCase

from fishtest.http.cookie_session import (
    HOST_ONLY_SESSION_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    password_stamp,
    session_secret_key,
)
from fishtest.http.session_middleware import session_signer
from fishtest.http.settings import AppSettings

GATED_PAGE = "/tests/machines?q=abc"


def attributes(set_cookie):
    """Return the attributes of a `Set-Cookie` header, in lower case."""
    return {part.strip().lower() for part in set_cookie.split(";")[1:]}


class TestHostOnlyCookie(UiUserTestCase):
    username = "TestCookieUser"

    def setUp(self):
        self.client = test_support.make_test_client(
            rundb=self.rundb,
            include_api=True,
            include_views=True,
            https_only=True,
        )
        self._ensure_user_can_login()

    def session_cookies(self, response):
        return {
            header.partition("=")[0]: header
            for header in response.headers.get_list("set-cookie")
            if SESSION_COOKIE_NAME in header.partition("=")[0]
        }

    def test_the_cookie_is_bound_to_the_host(self):
        for forwarded in (None, "https", "http"):
            with self.subTest(forwarded=forwarded):
                headers = {"X-Forwarded-Proto": forwarded} if forwarded else {}
                cookies = self.session_cookies(
                    self.client.get("/login", headers=headers)
                )
                self.assertEqual(cookies.keys(), {HOST_ONLY_SESSION_COOKIE_NAME})
                self.assertEqual(
                    attributes(cookies[HOST_ONLY_SESSION_COOKIE_NAME]),
                    {"path=/", "secure", "httponly", "samesite=lax"},
                )

    def test_a_login_and_a_logout_use_it(self):
        self._login_user()
        self.assertEqual(self.client.get(GATED_PAGE).url.path, "/tests/machines")
        self.assertEqual(self.client.post("/api/actions", json={}).status_code, 200)
        csrf = test_support.extract_csrf_token(self.client.get("/user").text)
        response = self.client.post(
            "/logout", data={"csrf_token": csrf}, follow_redirects=False
        )
        cookie = self.session_cookies(response)[HOST_ONLY_SESSION_COOKIE_NAME]
        self.assertIn("max-age=0", attributes(cookie))
        self.assertIn("secure", attributes(cookie))
        self.assertNotIn(HOST_ONLY_SESSION_COOKIE_NAME, self.client.cookies)

    def test_a_name_that_only_looks_like_it_is_ignored(self):
        # A browser lets another host of the site set these: to it they have no
        # `__Host-` prefix.
        self._login_user()
        value = self.client.cookies.get(HOST_ONLY_SESSION_COOKIE_NAME).encode()
        self.client.cookies.clear()
        name = HOST_ONLY_SESSION_COOKIE_NAME.encode()
        for before, after, opens in (
            (b"", b"", True),
            (b"a=b;  ", b" ", True),
            (b"\xa0", b"", False),
            (b"\x85", b"", False),
            (b"", b"\xa0", False),
            (b"\x1f", b"", False),
        ):
            with self.subTest(before=before, after=after):
                cookie = before + name + after + b"=" + value
                response = self.client.get(
                    GATED_PAGE, headers={"cookie": cookie}, follow_redirects=False
                )
                self.assertEqual(response.status_code == 200, opens)
                self.client.cookies.clear()

    def test_a_cookie_of_the_plain_name_is_ignored_and_expired(self):
        # Another host of the site can set this name, whoever signed its value.
        test_support.authenticate_client(self.client, username=self.username)
        response = self.client.get(GATED_PAGE, follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        plain = self.session_cookies(response)[SESSION_COOKIE_NAME]
        self.assertIn("max-age=0", attributes(plain))
        self.assertNotIn(SESSION_COOKIE_NAME, self.client.cookies)
        self.assertNotIn(
            SESSION_COOKIE_NAME, self.session_cookies(self.client.get("/login"))
        )


class TestPlainCookie(UiUserTestCase):
    username = "TestCookieUser"

    def test_a_site_served_over_http_keeps_the_plain_name(self):
        response = self.client.get("/login")
        self.assertTrue(
            response.headers["set-cookie"].startswith(f"{SESSION_COOKIE_NAME}=")
        )
        self.assertNotIn("secure", attributes(response.headers["set-cookie"]))


class TestCookieFollowsThePublicUrl(unittest.TestCase):
    def test_https_only(self):
        for url, https_only in (
            ("https://tests.example.org", True),
            ("HTTPS://tests.example.org/", True),
            ("http://tests.example.org", False),
            ("", False),
        ):
            with (
                self.subTest(url=url),
                mock.patch.dict("os.environ", {"FISHTEST_URL": url}),
            ):
                self.assertEqual(AppSettings.from_env().https_only, https_only)

    def test_the_app_passes_it_to_the_session_middleware(self):
        from fishtest import app as app_module

        for url, https_only in (("https://tests.example.org", True), (None, False)):
            settings = AppSettings(
                port=8000, primary_port=8000, is_primary_instance=True, public_url=url
            )
            with (
                self.subTest(url=url),
                mock.patch.object(
                    app_module.AppSettings, "from_env", return_value=settings
                ),
            ):
                app = app_module.create_app()
            options = [
                middleware.kwargs["https_only"]
                for middleware in app.user_middleware
                if middleware.cls.__name__ == "FishtestSessionMiddleware"
            ]
            self.assertEqual(options, [https_only])


class TestSessionKeys(unittest.TestCase):
    secret = "session-key-test-secret-0123456789"

    def setUp(self):
        environment = mock.patch.dict(
            "os.environ",
            {
                "FISHTEST_AUTHENTICATION_SECRET": self.secret,
                "CREDENTIALS_DIRECTORY": "",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    def test_the_cookie_is_signed_with_hmac_sha256(self):
        signed = session_signer(session_secret_key()).sign(b"value")
        value, _, signature = signed.rpartition(b".")
        key = hmac.digest(self.secret.encode(), b"fishtest session cookie", "sha256")
        self.assertEqual(
            itsdangerous.base64_decode(signature), hmac.digest(key, value, "sha256")
        )

    def test_the_default_signer_of_the_library_signs_no_session(self):
        signed = itsdangerous.TimestampSigner(self.secret).sign(b"value")
        with self.assertRaises(itsdangerous.BadSignature):
            session_signer(self.secret).unsign(signed)

    def test_the_password_stamp_has_a_key_of_its_own(self):
        # HKDF-Expand (RFC 5869) with SHA-256: T(1) = HMAC(secret, info | 0x01).
        key = hmac.digest(
            self.secret.encode(), b"fishtest password stamp\x01", "sha256"
        )
        message = b"SomeUser\0some password"
        self.assertEqual(
            password_stamp("SomeUser", "some password"),
            hmac.new(key, message, hashlib.sha256).hexdigest(),
        )


if __name__ == "__main__":
    unittest.main()
