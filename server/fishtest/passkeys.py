"""Check passkeys: keys a device holds and uses for this site alone (WebAuthn).

The `webauthn` library reads the answers of a browser and verifies the signature.
This module says what the site asks for and accepts, and keeps a challenge in the
session until its answer. The caller finds the user and stores the passkeys.
Details: docs/ui-reference.md (section: "Passkeys").
"""

from __future__ import annotations

import secrets
import time
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
from urllib.parse import urlsplit

import webauthn
from webauthn.helpers import (
    base64url_to_bytes,
    bytes_to_base64url,
    decode_credential_public_key,
    parse_authentication_credential_json,
    parse_client_data_json,
    parse_registration_credential_json,
)
from webauthn.helpers.cose import COSEAlgorithmIdentifier
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticationCredential,
    AuthenticatorSelectionCriteria,
    CredentialDeviceType,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from fishtest.http.settings import public_url

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

# The best first: a device takes the first it can make. Many make ES256 alone, on
# the curve P-256, which is on its way out; the record of a passkey names its
# algorithm, so its owner can be asked for a better one.
ALGORITHMS = {
    COSEAlgorithmIdentifier.ML_DSA_65: "ML-DSA-65",
    COSEAlgorithmIdentifier.ML_DSA_44: "ML-DSA-44",
    COSEAlgorithmIdentifier.ECDSA_SHA_384: "ES384",
    COSEAlgorithmIdentifier.ECDSA_SHA_256: "ES256",
    COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256: "RS256",
}
CHALLENGE_KEY = "passkey_challenge"
# The time a browser gives the user to answer (WebAuthn Level 3, section 15.1).
CHALLENGE_SECONDS = 5 * 60
CREDENTIAL_ID_MAX_BYTES = 1023
ANSWER_MAX_BYTES = 64 * 1024
_CHALLENGE_BYTES = 32
_USER_HANDLE_BYTES = 64

# What the library raises on an answer it cannot read, and on one it refuses.
_INVALID = (WebAuthnException, ValueError)

type Use = Literal["add", "login", "confirm"]


class PasskeySite(NamedTuple):
    """The site as passkeys know it: one works on no other."""

    rp_id: str
    origin: str


class PasskeyError(Exception):
    """An answer that proves nothing, with a reason for the log."""

    def __init__(self, *, reason: str) -> None:
        """Keep the reason, which holds no part of the answer."""
        super().__init__(reason)


def passkey_site() -> PasskeySite | None:
    """Return this site, or None where browsers have no passkeys.

    From `FISHTEST_URL` and never from a request, whose headers a client writes.
    Browsers need HTTPS, or the name localhost.
    """
    url = urlsplit(public_url() or "")
    if not url.hostname or (url.scheme != "https" and url.hostname != "localhost"):
        return None
    return PasskeySite(url.hostname, f"{url.scheme}://{url.netloc}".lower())


def _new_challenge(session_data: dict, use: Use, **more: str) -> bytes:
    """Remember a challenge in the session, in place of the one before."""
    challenge = secrets.token_bytes(_CHALLENGE_BYTES)
    session_data[CHALLENGE_KEY] = {
        "challenge": bytes_to_base64url(challenge),
        "use": use,
        "expires": int(time.time()) + CHALLENGE_SECONDS,
        **more,
    }
    return challenge


def take_challenge(session_data: dict, use: Use) -> dict[str, Any]:
    """Remove the challenge from the session and return it, for the one use it has."""
    pending = session_data.pop(CHALLENGE_KEY, None)
    if pending is None or pending["use"] != use or time.time() >= pending["expires"]:
        raise PasskeyError(reason="no-challenge")
    return pending


def _descriptors(
    passkeys: Iterable[Mapping[str, Any]],
) -> list[PublicKeyCredentialDescriptor]:
    return [
        PublicKeyCredentialDescriptor(id=base64url_to_bytes(passkey["_id"]))
        for passkey in passkeys
    ]


def options_to_add(
    session_data: dict,
    site: PasskeySite,
    username: str,
    passkeys: list[dict[str, Any]],
) -> str:
    """Return the JSON a browser makes a new passkey of `username` from.

    `passkeys` are those the user has: a device that holds one makes no second.
    """
    # The same handle for each passkey of a user. It is random, since a device
    # shows it to whoever asks.
    handle = (
        passkeys[0]["user_handle"]
        if passkeys
        else bytes_to_base64url(secrets.token_bytes(_USER_HANDLE_BYTES))
    )
    options = webauthn.generate_registration_options(
        rp_id=site.rp_id,
        rp_name="fishtest",
        user_id=base64url_to_bytes(handle),
        user_name=username,
        challenge=_new_challenge(session_data, "add", user_handle=handle),
        timeout=CHALLENGE_SECONDS * 1000,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=_descriptors(passkeys),
        supported_pub_key_algs=list(ALGORITHMS),
    )
    return webauthn.options_to_json(options)


def new_passkey(session_data: dict, site: PasskeySite, answer: str) -> dict[str, Any]:
    """Return the fields of the passkey a browser made, or raise PasskeyError."""
    pending = take_challenge(session_data, "add")
    try:
        credential = parse_registration_credential_json(_checked_size(answer))
        made = webauthn.verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(pending["challenge"]),
            expected_rp_id=site.rp_id,
            expected_origin=site.origin,
            require_user_verification=True,
            supported_pub_key_algs=list(ALGORITHMS),
        )
        _refuse_a_frame(credential.response.client_data_json)
        algorithm = decode_credential_public_key(made.credential_public_key).alg
    except _INVALID as e:
        raise _refused(e) from None
    if len(made.credential_id) > CREDENTIAL_ID_MAX_BYTES:
        raise PasskeyError(reason="credential-id-too-long")
    return {
        "_id": bytes_to_base64url(made.credential_id),
        "user_handle": pending["user_handle"],
        "rp_id": site.rp_id,
        "public_key": made.credential_public_key,
        "algorithm": ALGORITHMS[COSEAlgorithmIdentifier(algorithm)],
        "sign_count": made.sign_count,
        "synced": made.credential_device_type == CredentialDeviceType.MULTI_DEVICE,
    }


def options_to_prove(
    session_data: dict,
    site: PasskeySite,
    use: Literal["login", "confirm"],
    passkeys: Iterable[Mapping[str, Any]] = (),
) -> str:
    """Return the JSON a browser signs a challenge from.

    A login names no passkey: the device offers those it holds, and the page tells
    a stranger nothing. A confirmation names those of the user.
    """
    options = webauthn.generate_authentication_options(
        rp_id=site.rp_id,
        challenge=_new_challenge(session_data, use),
        timeout=CHALLENGE_SECONDS * 1000,
        allow_credentials=_descriptors(passkeys),
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return webauthn.options_to_json(options)


def parse_proof(answer: str) -> AuthenticationCredential:
    """Read the answer to a challenge, whose `id` names the passkey."""
    try:
        return parse_authentication_credential_json(_checked_size(answer))
    except _INVALID as e:
        raise _refused(e) from None


def check_proof(
    proof: AuthenticationCredential,
    passkey: Mapping[str, Any],
    site: PasskeySite,
    pending: Mapping[str, Any],
) -> int:
    """Return the new count of signatures of a passkey that signed a challenge.

    `pending` is what `take_challenge` returned. Raise PasskeyError for any other
    answer. The caller accepts a challenge once.
    """
    try:
        signed = webauthn.verify_authentication_response(
            credential=proof,
            expected_challenge=base64url_to_bytes(pending["challenge"]),
            expected_rp_id=site.rp_id,
            expected_origin=site.origin,
            credential_public_key=passkey["public_key"],
            # The library refuses a count that does not grow. A copied key shows
            # that way, and so does a faulty device, so the caller logs it.
            credential_current_sign_count=0,
            require_user_verification=True,
        )
        _refuse_a_frame(proof.response.client_data_json)
    except _INVALID as e:
        raise _refused(e) from None
    handle = bytes_to_base64url(proof.response.user_handle or b"")
    # A device may leave it out when the page named the passkeys.
    named = pending["use"] == "confirm" and not handle
    if not named and handle != passkey["user_handle"]:
        raise PasskeyError(reason="user-handle")
    synced = signed.credential_device_type == CredentialDeviceType.MULTI_DEVICE
    if synced != passkey["synced"]:
        raise PasskeyError(reason="synced-changed")
    return signed.new_sign_count


def _checked_size(answer: str) -> str:
    if len(answer) > ANSWER_MAX_BYTES:
        raise PasskeyError(reason="answer-too-long")
    return answer


def _refuse_a_frame(client_data: bytes) -> None:
    """Refuse an answer another site asked for by showing this one in a frame."""
    if parse_client_data_json(client_data).cross_origin:
        raise PasskeyError(reason="cross-origin")


def _refused(error: Exception) -> PasskeyError:
    # The type alone: the text of the library quotes the answer.
    return PasskeyError(reason=type(error).__name__)
