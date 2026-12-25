import base64
import hashlib
import hmac
import math
import re
import secrets
import string
import threading
import time
import zlib
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError
from valgebra import ValidationError

import fishtest.github_api as gh
from fishtest import passkeys
from fishtest.constants import (
    API_TOKEN_SCOPES,
    APPROVER_RECOVERY_CODE_HOURS,
    PASSKEY_CHALLENGES_KEPT,
    PASSKEYS_MAX,
    WORKER_SCOPE,
)
from fishtest.github_login import github_app
from fishtest.http.cookie_session import (
    GITHUB_STAMP_KEY,
    PASSKEY_STAMP_KEY,
    session_matches_a_passkey,
    session_matches_github_link,
    session_matches_password,
    session_seconds_left,
)
from fishtest.http.settings import (
    FAILED_LOGIN_BURST,
    FAILED_LOGIN_REFILL_S,
    GITHUB_PENDING_LINK_MINUTES,
)
from fishtest.lru_cache import lru_cache
from fishtest.schemas import (
    api_token_schema,
    github_link_schema,
    github_pending_link_schema,
    passkey_schema,
    recovery_code_schema,
    user_schema,
)
from fishtest.schemas import tests_repo as tests_repo_schema

DEFAULT_MACHINE_LIMIT = 16


def _quoted(username):
    """Return a username a client sent as one short, escaped log field."""
    return repr(username[:64])


class FailedLogins:
    """Count the failed password checks of each account from each address.

    A bucket per account and client address holds `burst` failures and gets one
    back every `refill_s` seconds. Keying on the address too means no one can
    lock an account's workers out from elsewhere. The counts live in the process,
    so each server instance keeps its own, and only the newest `max_pairs`
    pairs are kept.
    """

    def __init__(
        self,
        burst,
        refill_s,
        *,
        max_pairs=100_000,
        clock=time.monotonic,
    ):
        self._burst = float(burst)
        self._refill_s = refill_s
        self._max_pairs = max_pairs
        self._clock = clock
        self._lock = threading.Lock()
        # (username, address) -> (failures left, time of the last count)
        self._pairs = {}

    def _left(self, pair, now):
        left, last = self._pairs.get(pair, (self._burst, now))
        return min(self._burst, left + (now - last) / self._refill_s)

    def retry_after(self, username, address):
        """Return 0, or the seconds until the pair may try a password again."""
        with self._lock:
            left = self._left((username, address), self._clock())
        return 0.0 if left >= 1 else (1 - left) * self._refill_s

    def record(self, username, address):
        """Count a failure, and report whether it was the last one left."""
        with self._lock:
            now = self._clock()
            pair = (username, address)
            left = self._left(pair, now) - 1
            # Reinserted, so the oldest pair comes first and goes first.
            self._pairs.pop(pair, None)
            self._pairs[pair] = (left, now)
            while len(self._pairs) > self._max_pairs:
                del self._pairs[next(iter(self._pairs))]
        if left < 1:
            print(f"Login throttled: {_quoted(username)} from {address}", flush=True)
        return left < 1

    @staticmethod
    def message(retry_after):
        """Name the wait a refused attempt must make, in minutes."""
        return (
            "Too many failed logins from this address. Try again in "
            f"{math.ceil(retry_after / 60)} minutes."
        )

    def clear(self):
        """Forget every count."""
        with self._lock:
            self._pairs.clear()


failed_logins = FailedLogins(FAILED_LOGIN_BURST, FAILED_LOGIN_REFILL_S)

# 43 base62 characters, 256 random bits, then their CRC-32 in 6 base62
# characters. The checksum tells a token from a typo or from junk without a
# database read, and lets a secret scanner match tokens offline.
API_TOKEN_SHAPE = re.compile(r"fst_[0-9A-Za-z]{49}")
_BASE62 = string.digits + string.ascii_uppercase + string.ascii_lowercase
# A token's last use is stored to the hour, so its requests cost no write each.
_API_TOKEN_LAST_USED_STEP = timedelta(hours=1)
_API_TOKEN_RANDOM_LENGTH = 43
_API_TOKEN_CHECKSUM_LENGTH = 6


def _api_token_checksum(random_part):
    number = zlib.crc32(random_part.encode())
    digits = []
    for _ in range(_API_TOKEN_CHECKSUM_LENGTH):
        number, digit = divmod(number, len(_BASE62))
        digits.append(_BASE62[digit])
    return "".join(reversed(digits))


def _new_api_token():
    random_part = "".join(
        secrets.choice(_BASE62) for _ in range(_API_TOKEN_RANDOM_LENGTH)
    )
    return f"fst_{random_part}{_api_token_checksum(random_part)}"


def is_api_token(token):
    """Report whether a string has the shape and the checksum of an API token."""
    if not API_TOKEN_SHAPE.fullmatch(token):
        return False
    random_part = token[4 : 4 + _API_TOKEN_RANDOM_LENGTH]
    return token[-_API_TOKEN_CHECKSUM_LENGTH:] == _api_token_checksum(random_part)


def validate_user(user):
    try:
        user_schema.validate(user)
    except ValidationError as e:
        message = f"The user object does not validate: {str(e)}"
        print(message, flush=True)
        raise ValidationError(message) from None


def _hash_api_token(token):
    # A token is 256 random bits, so it cannot be guessed offline from its hash
    # and a fast hash can serve as the lookup key.
    return hashlib.sha256(token.encode()).hexdigest()


_RECOVERY_CODE_BYTES = 15


def _new_recovery_code():
    # 24 letters and digits in groups of four, without the 0, 1, 8 and 9 a reader
    # takes for a letter.
    code = base64.b32encode(secrets.token_bytes(_RECOVERY_CODE_BYTES)).decode()
    return "-".join(code[i : i + 4] for i in range(0, len(code), 4))


def _hash_recovery_code(code):
    # 120 random bits: from 112 on a fast hash without salt will do (NIST SP
    # 800-63B-4, section 3.1.2.2). The user can type it without the groups.
    typed = "".join(code.split()).replace("-", "").upper()
    return hashlib.sha256(typed.encode()).hexdigest()


GITHUB_REQUEST_EXPIRED = "The GitHub request has expired. Try again."


def _is_active(user):
    return not (user is None or user.get("blocked") or user.get("pending"))


def _api_token_scopes(user):
    approver = user is not None and "group:approvers" in user.get("groups", [])
    return tuple(scope for scope in API_TOKEN_SCOPES if approver or scope != "admin")


def _login_error(user_message, code, log_message):
    print(log_message, flush=True)
    return {"error": user_message, "error_code": code}


def _account_state_error(user, address):
    """Return the error that refuses a blocked or pending user a login, or None.

    Every login asks it, whatever proved who the user is.
    """
    username = user["username"]
    if user.get("blocked"):
        return _login_error(
            "Your account is blocked.",
            "blocked",
            f"Login rejected (account blocked): {_quoted(username)}, from: {address}",
        )
    if user.get("pending"):
        return _login_error(
            "Your account is pending approval.",
            "pending",
            f"Login rejected (pending approval): {_quoted(username)}, from: {address}",
        )
    return None


def _password_bind(key, username, password):
    # Keyed with the random id of the link or passkey and not with a secret of the
    # site, whose rotation would end every one.
    message = f"{username}\0{password}".encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _passkey_bind(passkey_id, user):
    return _password_bind(
        passkey_id.encode(), user["username"], user.get("password", "")
    )


class ApiTokenGrant(NamedTuple):
    """The user an API token acts for, and what it allows."""

    username: str
    scope: str


class UserDb:
    def __init__(self, db):
        self.db = db
        self.users = self.db["users"]
        self.user_cache = self.db["user_cache"]
        self.api_tokens = self.db["api_tokens"]
        self.github_links = self.db["github_links"]
        self.github_pending_links = self.db["github_pending_links"]
        self.passkeys = self.db["passkeys"]
        self.recovery_codes = self.db["recovery_codes"]
        self.top_month = self.db["top_month"]

    def clear_cache(self):
        self.get_pending.cache_clear()
        self.find_by_username.cache_clear()
        self.get_usernames.cache_clear()
        self._worker_token_grant.cache_clear()

    @lru_cache(
        expiration=120, refresh=False, filter=lambda f, args, kw, val: val is not None
    )
    def find_by_username(self, name):
        return self.users.find_one({"username": name})

    def find_by_email(self, email):
        return self.users.find_one({"email": email})

    def authenticate(self, username, password, address=None, *, cached=False):
        """Check a password, or return an error for the user and its code.

        With the client's `address`, an account that failed `FAILED_LOGIN_BURST`
        times from it is refused before the password is compared, so a guess
        past the burst teaches nothing.

        `cached` takes a user up to two minutes old, for the calls of the workers,
        and still refuses no password without a look at the database.
        """

        user = self.get_user(username) if cached else self.read_user(username)
        if user is None:
            # Avoid username enumeration: user-facing message is identical to wrong-password.
            return _login_error(
                "Invalid username or password.",
                "invalid_credentials",
                f"Login failed (unknown user): {_quoted(username)}, from: {address}",
            )

        if address is not None:
            retry_after = failed_logins.retry_after(username, address)
            if retry_after:
                return {
                    "error": failed_logins.message(retry_after),
                    "error_code": "throttled",
                    "retry_after": math.ceil(retry_after),
                }

        if cached and user.get("password") != password:
            user = self.read_user(username) or user
        if user.get("password") != password:
            if address is not None:
                failed_logins.record(username, address)
            return _login_error(
                "Invalid username or password.",
                "invalid_credentials",
                f"Login failed (wrong password): {_quoted(username)}, from: {address}",
            )

        return _account_state_error(user, address) or {
            "username": username,
            "authenticated": True,
        }

    def authenticate_worker(self, username, password, address):
        """Check what a worker sends as its password: the password or a token.

        The token is the user's own and of any scope but `read`. Both checks take an
        answer up to two minutes old.
        """
        if not is_api_token(password):
            return self.authenticate(username, password, address, cached=True)
        grant = self._worker_token_grant(password)
        if grant is None or grant.username != username:
            return _login_error(
                "Invalid username or password.",
                "invalid_credentials",
                f"Login failed (wrong API token): {_quoted(username)}, from: {address}",
            )
        if grant.scope == "read":
            return _login_error(
                f"This API token has the {grant.scope} scope, not {WORKER_SCOPE}.",
                "insufficient_scope",
                f"Login failed (token scope): {_quoted(username)}, from: {address}",
            )
        return {"username": username, "authenticated": True}

    @lru_cache(
        expiration=120, refresh=False, filter=lambda f, args, kw, val: val is not None
    )
    def _worker_token_grant(self, token):
        return self.api_token_grant(token)

    def authenticate_github(self, account, address):
        """Return the user a GitHub account is linked to, or an error and its code.

        The caller has the account from GitHub itself. The user comes with the
        password and the id of the link, which stamp the session.
        """
        link = self.github_links.find_one({"_id": account.id})
        user = self._github_link_user(link)
        if user is None:
            return _login_error(
                f"No user is linked to the GitHub account {account.login}.",
                "unlinked",
                "Login rejected (GitHub account without a user): "
                f"id: {account.id}, login: {account.login}, from: {address}",
            )
        error = _account_state_error(user, address)
        if error:
            return error
        # The link and never the user: a login changes nothing of the account.
        self.github_links.update_one(
            {"_id": link["_id"], "link_id": link["link_id"]},
            {"$set": {"login": account.login, "last_login_at": datetime.now(UTC)}},
        )
        return {
            "username": user["username"],
            "authenticated": True,
            "password": user.get("password", ""),
            "link_id": link["link_id"],
        }

    def authenticate_passkey(self, site, session_data, answer, address):
        """Return the user whose passkey answered the challenge, or an error.

        The challenge is in the session. The user comes with the password and the
        id of the passkey, which stamp the new session.
        """
        try:
            pending = passkeys.take_challenge(session_data, "login")
            user, passkey = self.prove_passkey(site, pending, answer)
        except passkeys.PasskeyError as e:
            return _login_error(
                "The passkey was not accepted. Try again, or log in another way.",
                "invalid_credentials",
                f"Login failed (passkey: {e}), from: {address}",
            )
        return _account_state_error(user, address) or {
            "username": user["username"],
            "authenticated": True,
            "password": user.get("password", ""),
            "passkey_id": passkey["_id"],
        }

    def recovery_code(self, username):
        """Return the record of the recovery code of a user, or None.

        A code made under another password ends here: whoever knew the old one could
        have made it.
        """
        user = self._login_state(username)
        record = user and self.recovery_codes.find_one({"_id": user["_id"]})
        if not record:
            return None
        if "expires_at" in record and datetime.now(UTC) >= record["expires_at"]:
            self.remove_recovery_code(username, "expired")
            return None
        bind = _password_bind(
            bytes.fromhex(record["code_hash"]), username, user.get("password", "")
        )
        if not hmac.compare_digest(record["password_bind"], bind):
            self.remove_recovery_code(username, "password_changed")
            return None
        return record

    def create_recovery_code(self, username, *, approver=None):
        """Replace the recovery code of a user and return the new one.

        Only the hash is stored, so this is the only time the code exists. An
        `approver` lets another user back in with one that ends soon, and gets None
        for a user who is blocked, pending or an approver too.
        """
        user = self._login_state(username)
        if user is None or (approver and not self.can_be_let_in(user)):
            return None
        code = _new_recovery_code()
        code_hash = _hash_recovery_code(code)
        record = {
            "_id": user["_id"],
            "code_hash": code_hash,
            "password_bind": _password_bind(
                bytes.fromhex(code_hash), username, user.get("password", "")
            ),
            "created_at": datetime.now(UTC),
        }
        if approver:
            lifetime = timedelta(hours=APPROVER_RECOVERY_CODE_HOURS)
            record["expires_at"] = record["created_at"] + lifetime
        recovery_code_schema.validate(record)
        self.recovery_codes.replace_one({"_id": user["_id"]}, record, upsert=True)
        by = f", by: {approver}" if approver else ""
        print(f"Recovery code created for user: {username}{by}", flush=True)
        return code

    @staticmethod
    def can_be_let_in(user):
        """Report whether an approver may create a recovery code for this user.

        One approver alone, or a copy of the approver's session, takes over no
        account that approves runs.
        """
        return _is_active(user) and "group:approvers" not in user.get("groups", [])

    def remove_recovery_code(self, username, reason):
        """Remove the recovery code of a user, and report whether there was one."""
        user = self._login_state(username)
        if user is None:
            return False
        deleted = self.recovery_codes.delete_one({"_id": user["_id"]}).deleted_count
        if deleted:
            print(
                f"Recovery code removed from user: {username}, reason: {reason}",
                flush=True,
            )
        return bool(deleted)

    def authenticate_recovery_code(self, username, code, address):
        """Use up the recovery code of a user, or return an error and its code.

        A failure counts as a failed login. The user comes with the password, which
        stamps the session.
        """
        user = self._login_state(username)
        retry_after = user and failed_logins.retry_after(username, address)
        if retry_after:
            return {
                "error": failed_logins.message(retry_after),
                "error_code": "throttled",
                "retry_after": math.ceil(retry_after),
            }
        record = self.recovery_code(username)
        code_hash = _hash_recovery_code(code)
        if not record or not hmac.compare_digest(record["code_hash"], code_hash):
            if user is not None:
                failed_logins.record(username, address)
            return _login_error(
                "Invalid username or recovery code.",
                "invalid_credentials",
                f"Login failed (recovery code): {_quoted(username)}, from: {address}",
            )
        error = _account_state_error(user, address)
        if error:
            return error
        # Of two requests with the code, on whichever instance, one deletes it.
        used = {"_id": user["_id"], "code_hash": code_hash}
        if not self.recovery_codes.delete_one(used).deleted_count:
            return _login_error(
                "Invalid username or recovery code.",
                "invalid_credentials",
                f"Login failed (used recovery code): {username}, from: {address}",
            )
        return {
            "username": username,
            "authenticated": True,
            "password": user.get("password", ""),
        }

    def log_login(self, username, method, address):
        """Write a login on a page to the server log."""
        print(
            f"Login of user: {username}, method: {method}, from: {address}",
            flush=True,
        )

    def create_api_token(self, username, scope, lifetime_days=None):
        """Replace the user's token of `scope` and return the new one.

        Only the hash is stored, so this is the only time the token exists. A blocked
        or pending user, or a scope the user may not hold, gets None and no token. A
        `worker` token has no lifetime, and one of another scope needs it.
        """
        if not self.is_active_user(username) or scope not in self.api_token_scopes(
            username,
        ):
            return None
        token = _new_api_token()
        now = datetime.now(UTC)
        record = {
            "token_hash": _hash_api_token(token),
            "username": username,
            "scope": scope,
            "created_at": now,
        }
        if scope != WORKER_SCOPE and lifetime_days is not None:
            record["expires_at"] = now + timedelta(days=lifetime_days)
        api_token_schema.validate(record)
        self.api_tokens.replace_one(
            {"username": username, "scope": scope},
            record,
            upsert=True,
        )
        self._worker_token_grant.cache_clear()
        print(f"API token created for user: {username}, scope: {scope}", flush=True)
        return token

    def revoke_api_token(self, username, *, scope=None, revoked_by=None):
        """Remove the user's token of `scope`, or every token of the user.

        Report whether there was one. `revoked_by` names an approver who ends
        another user's tokens.
        """
        query = {"username": username}
        if scope is not None:
            query["scope"] = scope
        # delete_many: without the unique index, concurrent creates can leave two.
        deleted = self.api_tokens.delete_many(query).deleted_count
        self._worker_token_grant.cache_clear()
        if deleted:
            of = f", scope: {scope}" if scope is not None else ""
            by = f", by: {revoked_by}" if revoked_by else ""
            print(f"API token revoked for user: {username}{of}{by}", flush=True)
        return bool(deleted)

    def revoke_presented_api_token(self, token):
        """Delete the token a holder presents, and report whether it existed.

        Whoever finds a leaked token ends it this way, without its owner's login.
        """
        if not is_api_token(token):
            return False
        record = self.api_tokens.find_one_and_delete(
            {"token_hash": _hash_api_token(token)},
        )
        if record is None:
            return False
        self._worker_token_grant.cache_clear()
        print(
            "API token revoked by a holder for user: "
            f"{record['username']}, scope: {record['scope']}",
            flush=True,
        )
        return True

    def get_api_tokens(self, username):
        """Return the user's tokens, each record under its scope."""
        return {
            record["scope"]: record
            for record in self.api_tokens.find({"username": username})
        }

    def _login_state(self, username):
        # The database and not the per-process user cache, so a block or a password
        # change reaches every instance at once. Anonymous requests never get here.
        return self.users.find_one(
            {"username": username},
            {"username": 1, "blocked": 1, "pending": 1, "password": 1, "groups": 1},
        )

    def is_active_user(self, username):
        """Report whether a user exists and is neither blocked nor pending."""
        return _is_active(self._login_state(username))

    def api_token_scopes(self, username):
        """Return the scopes the user may hold a token of: `admin` for an approver."""
        return _api_token_scopes(self._login_state(username))

    def is_current_session(self, session_data, username):
        """Report whether a session is in its lifetime, its user and password current.

        A session without a stamp fails this, so it cannot outlive a password change
        that happened before its next use. The session of a GitHub login also needs
        its link, and the settings of the GitHub App; the one of a passkey needs the
        passkey.
        """
        if not session_seconds_left(session_data):
            return False
        user = self._login_state(username)
        if user is None or user.get("blocked") or user.get("pending"):
            return False
        if not session_matches_password(
            session_data, username, user.get("password", "")
        ):
            return False
        if PASSKEY_STAMP_KEY in session_data:
            held = self.passkeys.find({"user_id": user["_id"]}, {"_id": 1})
            return session_matches_a_passkey(session_data, (key["_id"] for key in held))
        if GITHUB_STAMP_KEY not in session_data:
            return True
        app = github_app()
        link = self.github_links.find_one({"user_id": user["_id"]})
        return (
            app is not None
            and link is not None
            and session_matches_github_link(
                session_data, link["link_id"], app.client_secret
            )
        )

    def api_token_grant(self, token):
        """Return the active user a token acts for and its scope, or None.

        None for a token that is malformed, unknown or expired, whose user is
        blocked or pending, or whose scope the user may no longer hold.
        """
        if not is_api_token(token):
            return None
        record = self.api_tokens.find_one({"token_hash": _hash_api_token(token)})
        now = datetime.now(UTC)
        # The TTL index deletes an expired token within a minute or so.
        if record is None or ("expires_at" in record and now >= record["expires_at"]):
            return None
        username = record["username"]
        user = self._login_state(username)
        if not _is_active(user):
            # A block written outside the app leaves the token, and an unblock
            # would bring it back, so it ends here.
            self.revoke_api_token(username)
            return None
        if record["scope"] not in _api_token_scopes(user):
            # An approver's `admin` token ends when the user leaves the group.
            self.revoke_api_token(username, scope=record["scope"])
            return None
        last_used = record.get("last_used_at")
        if last_used is None or now - last_used >= _API_TOKEN_LAST_USED_STEP:
            self.api_tokens.update_one(
                {"_id": record["_id"]},
                {"$set": {"last_used_at": now}},
            )
        return ApiTokenGrant(username, record["scope"])

    def propose_github_link(self, username, account):
        """Keep a GitHub account until its user confirms it, and return the key.

        `username` is None for a visitor who signs up.
        """
        pending = {
            "_id": secrets.token_hex(16),
            "github_id": account.id,
            "login": account.login,
            "user_id": self._login_state(username)["_id"] if username else None,
            "expires_at": datetime.now(UTC)
            + timedelta(minutes=GITHUB_PENDING_LINK_MINUTES),
        }
        github_pending_link_schema.validate(pending)
        self.github_pending_links.insert_one(pending)
        return pending["_id"]

    def proposed_github_link(self, username, key):
        """Return the GitHub account that waits under `key`, or None.

        It waits for one user, or with `username` None for a visitor who signs up.
        """
        return self.github_pending_links.find_one(
            {
                "_id": key,
                "user_id": self._login_state(username)["_id"] if username else None,
                # The TTL index deletes an expired one within a minute or so.
                "expires_at": {"$gt": datetime.now(UTC)},
            },
        )

    def confirm_github_link(self, username, password, key, *, signup=False):
        """Link the GitHub account that waits under `key`, or return why it did not.

        `password` is the user's, or "" for none: the link ends with it. `signup`
        takes the account that waited for the user to sign up. Return None for a
        link made, and otherwise the message for the user.
        """
        pending = self.proposed_github_link(None if signup else username, key)
        if (
            pending is None
            or not self.github_pending_links.delete_one({"_id": key}).deleted_count
        ):
            return GITHUB_REQUEST_EXPIRED
        user = self._login_state(username)
        if user is None:
            return GITHUB_REQUEST_EXPIRED
        if self.github_link(username) is not None:
            return "Not linked: your account has a GitHub account. Unlink it first."
        other = self.github_links.find_one({"_id": pending["github_id"]})
        if self._github_link_user(other) is not None:
            return (
                f"Not linked: the GitHub account {pending['login']} is linked to "
                "another user. Unlink it there first."
            )
        link_id = secrets.token_hex(16)
        link = {
            "_id": pending["github_id"],
            "login": pending["login"],
            "user_id": user["_id"],
            "link_id": link_id,
            "password_bind": _password_bind(bytes.fromhex(link_id), username, password),
            "linked_at": datetime.now(UTC),
        }
        github_link_schema.validate(link)
        try:
            self.github_links.insert_one(link)
        except DuplicateKeyError:
            return "Not linked: another request was faster. Look at your account page."
        print(
            f"GitHub account linked to user: {username}, "
            f"id: {link['_id']}, login: {link['login']}",
            flush=True,
        )
        return None

    def github_link(self, username):
        """Return the GitHub link of a user, or None."""
        user = self._login_state(username)
        if user is None:
            return None
        return self._bound_github_link(
            user,
            self.github_links.find_one({"user_id": user["_id"]}),
        )

    def _github_link_user(self, link):
        """Return the user a link stands for, or None for no link or a dead one.

        A dead link ends here, so it does not hold the GitHub account: its user
        was deleted by hand, or has another password since.
        """
        if link is None:
            return None
        user = self.users.find_one({"_id": link["user_id"]})
        if user is None:
            self.github_links.delete_one(
                {"_id": link["_id"], "link_id": link["link_id"]},
            )
        elif self._bound_github_link(user, link) is None:
            return None
        return user

    def _bound_github_link(self, user, link):
        """Return the link of a user if it was made under the current password.

        Another one ends here, however the password changed: whoever knew the old
        one could have made the link.
        """
        if link is None:
            return None
        username = user["username"]
        bind = _password_bind(
            bytes.fromhex(link["link_id"]), username, user.get("password", "")
        )
        if not hmac.compare_digest(link["password_bind"], bind):
            self.remove_github_link(username, "password_changed")
            return None
        return link

    def remove_github_link(self, username, kind, *, removed_by=None):
        """Remove the GitHub link of a user, and report whether there was one.

        The server log names the reason, `kind`, and the approver, `removed_by`.
        """
        user = self._login_state(username)
        if user is None:
            return False
        removed = False
        # Every one: without the unique index two concurrent links can exist.
        for link in self.github_links.find({"user_id": user["_id"]}):
            if not self.github_links.delete_one(
                {"_id": link["_id"], "link_id": link["link_id"]},
            ).deleted_count:
                continue
            removed = True
            by = f", by: {removed_by}" if removed_by else ""
            print(
                f"GitHub account unlinked from user: {username}, "
                f"id: {link['_id']}, login: {link['login']}, reason: {kind}{by}",
                flush=True,
            )
        return removed

    def get_passkeys(self, username, site):
        """Return the passkeys a user has for a site, the oldest first."""
        user = self._login_state(username)
        if user is None:
            return []
        found = self.passkeys.find(
            {"user_id": user["_id"], "rp_id": site.rp_id},
            sort=[("created_at", ASCENDING), ("_id", ASCENDING)],
        )
        return [passkey for passkey in found if self._is_bound_passkey(user, passkey)]

    def _is_bound_passkey(self, user, passkey):
        """Report whether a passkey was added under the user's current password.

        Another one ends here, however the password changed: whoever knew the old
        one could have added it.
        """
        bind = _passkey_bind(passkey["_id"], user)
        if hmac.compare_digest(passkey["password_bind"], bind):
            return True
        self._delete_passkey(user["username"], passkey, "password_changed")
        return False

    def add_passkey(self, username, name, made):
        """Store a passkey `passkeys.new_passkey()` read, or return why it did not."""
        user = self._login_state(username)
        if user is None:
            return "Not added: the user does not exist."
        held = {"user_id": user["_id"], "rp_id": made["rp_id"]}
        if self.passkeys.count_documents(held) >= PASSKEYS_MAX:
            return f"Not added: you have {PASSKEYS_MAX} passkeys. Remove one first."
        passkey = {
            **made,
            "user_id": user["_id"],
            "name": name,
            "password_bind": _passkey_bind(made["_id"], user),
            "created_at": datetime.now(UTC),
            "used_challenges": [],
        }
        passkey_schema.validate(passkey)
        try:
            # An insert and never an update: whoever sends the id of a passkey of
            # another user would else replace its key or lock the user out.
            self.passkeys.insert_one(passkey)
        except DuplicateKeyError:
            return "Not added: this passkey is in use already."
        self._log_passkey("added to", username, passkey)
        return None

    def prove_passkey(self, site, pending, answer, *, username=None):
        """Return the user and the passkey that signed a challenge, once.

        `pending` is the challenge from the session. With `username` only a passkey
        of this user will do. Raise PasskeyError for an answer that proves nothing.
        """
        proof = passkeys.parse_proof(answer)
        passkey = self.passkeys.find_one({"_id": proof.id, "rp_id": site.rp_id})
        user = passkey and self.users.find_one({"_id": passkey["user_id"]})
        if not user or not self._is_bound_passkey(user, passkey):
            raise passkeys.PasskeyError(reason="unknown-passkey")
        if username not in (None, user["username"]):
            raise passkeys.PasskeyError(reason="passkey-of-another-user")
        count = passkeys.check_proof(proof, passkey, site, pending)
        # A copy of the session cookie holds the challenge too, so this write
        # decides who used it, on whichever instance.
        used = self.passkeys.update_one(
            {"_id": passkey["_id"], "used_challenges": {"$ne": pending["challenge"]}},
            {
                "$set": {"sign_count": count, "last_used_at": datetime.now(UTC)},
                "$push": {
                    "used_challenges": {
                        "$each": [pending["challenge"]],
                        "$slice": -PASSKEY_CHALLENGES_KEPT,
                    }
                },
            },
        )
        if not used.modified_count:
            raise passkeys.PasskeyError(reason="used-challenge")
        if 0 < passkey["sign_count"] >= count:
            self._log_passkey("without a higher count, of", user["username"], passkey)
        return user, passkey

    def remove_passkey(self, username, passkey_id, *, removed_by=None):
        """Remove a passkey of this user, and report whether there was one."""
        user = self._login_state(username)
        passkey = user and self.passkeys.find_one(
            {"_id": passkey_id, "user_id": user["_id"]}
        )
        if not passkey:
            return False
        return self._delete_passkey(username, passkey, "removed", removed_by)

    def remove_passkeys(self, username, reason, *, removed_by=None):
        """Remove every passkey of a user, and return how many there were."""
        user = self._login_state(username)
        if user is None:
            return 0
        return sum(
            self._delete_passkey(username, passkey, reason, removed_by)
            for passkey in self.passkeys.find({"user_id": user["_id"]})
        )

    def _delete_passkey(self, username, passkey, reason, removed_by=None):
        by = f", by: {removed_by}" if removed_by else ""
        deleted = self.passkeys.delete_one({"_id": passkey["_id"]}).deleted_count
        if deleted:
            self._log_passkey(f"removed ({reason}{by}) from", username, passkey)
        return bool(deleted)

    def _log_passkey(self, event, username, passkey):
        print(
            f"Passkey {event} user: {username}, algorithm: {passkey['algorithm']}, "
            f"site: {passkey['rp_id']}",
            flush=True,
        )

    def get_users(self):
        return self.users.find(sort=[("_id", ASCENDING)])

    @lru_cache(maxsize=1, expiration=30, refresh=False)
    def get_usernames(self):
        usernames = self.users.distinct("username")
        return sorted(
            [
                username
                for username in usernames
                if isinstance(username, str) and username
            ],
            key=str.lower,
        )

    @lru_cache(expiration=1, refresh=False)
    def get_pending(self):
        return list(self.users.find({"pending": True}, sort=[("_id", ASCENDING)]))

    def get_blocked(self):
        return list(self.users.find({"blocked": True}, sort=[("_id", ASCENDING)]))

    def get_user(self, username):
        return self.find_by_username(username)

    def get_user_groups(self, username):
        user = self.get_user(username)
        if user is not None:
            groups = user["groups"]
            return groups

    def add_user_group(self, username, group):
        user = self.read_user(username)
        user["groups"].append(group)
        self.save_user(user, "groups")

    def create_user(self, username, password, email, tests_repo):
        """Create a pending user, with `password` None for a login by GitHub alone."""
        try:
            if self.find_by_username(username) or self.find_by_email(email):
                return False
            # insert the new user in the db
            user = {
                "username": username,
                **({} if password is None else {"password": password}),
                "registration_time": datetime.now(UTC),
                "pending": True,
                "blocked": False,
                "email": email,
                "groups": [],
                "tests_repo": gh.canonicalize_repo_url(tests_repo),
                "machine_limit": DEFAULT_MACHINE_LIMIT,
            }
            validate_user(user)
            self.users.insert_one(user)
            self.clear_cache()

            return True
        except Exception:
            return None

    def read_user(self, username):
        """Return a user from the database, for a caller that changes it.

        `get_user()` returns the document of the cache, up to two minutes old and
        shared by every request.
        """
        return self.users.find_one({"username": username})

    def save_user(self, user, *fields):
        """Write the named fields of a user, or the whole user without a name.

        The database can hold a newer password than `user`, and a whole user
        writes the older one back.
        """
        if "tests_repo" in user:
            user["tests_repo"] = gh.canonicalize_repo_url(user["tests_repo"])
        validate_user(user)
        if fields:
            self.users.update_one(
                {"_id": user["_id"]},
                {"$set": {field: user[field] for field in fields}},
            )
        else:
            self.users.replace_one({"_id": user["_id"]}, user)
        self.clear_cache()

    def save_tests_repo(self, username, tests_repo):
        """Store the tests repository of a user and nothing else.

        The caller can hold a copy of the user cached before another instance changed
        the password, which save_user would write back.
        """
        tests_repo = gh.canonicalize_repo_url(tests_repo)
        tests_repo_schema.validate(tests_repo)
        self.users.update_one(
            {"username": username},
            {"$set": {"tests_repo": tests_repo}},
        )
        self.clear_cache()

    def forget_logins(self, user):
        """Delete every login of a user who is removed but the password."""
        for collection in (
            self.github_links,
            self.github_pending_links,
            self.passkeys,
        ):
            collection.delete_many({"user_id": user["_id"]})
        self.recovery_codes.delete_one({"_id": user["_id"]})

    def remove_user(self, user, rejector):
        # Before the user, so a failure in between leaves no link without one.
        self.forget_logins(user)
        result = self.users.delete_one({"_id": user["_id"]})
        if result.deleted_count > 0:
            # User successfully deleted
            self.clear_cache()
            # The username can be registered again.
            self.revoke_api_token(user["username"])
            # logs rejected users to the server
            print(
                f"user: {user['username']} with email: {user['email']} was rejected by: {rejector}",
                flush=True,
            )
            return True
        else:
            # User not found
            return False

    def get_machine_limit(self, username):
        user = self.get_user(username)
        if user and "machine_limit" in user:
            return user["machine_limit"]
        return DEFAULT_MACHINE_LIMIT
