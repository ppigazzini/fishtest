# ruff: noqa: ANN003, ANN201, ANN202, ANN204, D102, D107
"""A device that makes and uses passkeys for the tests, and can be told to cheat."""

import hashlib
import json
import secrets

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, mldsa, padding, rsa
from webauthn import base64url_to_bytes
from webauthn.helpers import bytes_to_base64url

ALGORITHMS = {
    "ES256": -7,
    "ES384": -35,
    "ML-DSA-44": -48,
    "ML-DSA-65": -49,
    "RS256": -257,
    # Three the site does not offer.
    "EdDSA": -8,
    "ES512": -36,
    "ML-DSA-87": -50,
}
_CURVES = {
    "ES256": (ec.SECP256R1(), 1, hashes.SHA256()),
    "ES384": (ec.SECP384R1(), 2, hashes.SHA384()),
    "ES512": (ec.SECP521R1(), 3, hashes.SHA512()),
}
_LATTICES = {
    "ML-DSA-44": mldsa.MLDSA44PrivateKey,
    "ML-DSA-65": mldsa.MLDSA65PrivateKey,
    "ML-DSA-87": mldsa.MLDSA87PrivateKey,
}
PRESENT, VERIFIED, SYNCABLE, SYNCED, HAS_KEY = 1, 4, 8, 16, 64


class _Key:
    def __init__(self, algorithm):
        self.algorithm = algorithm
        if algorithm in _CURVES:
            self.private = ec.generate_private_key(_CURVES[algorithm][0])
        elif algorithm in _LATTICES:
            self.private = _LATTICES[algorithm].generate()
        else:
            self.private = rsa.generate_private_key(65537, 2048)

    def cose(self):
        public = self.private.public_key()
        head = {3: ALGORITHMS[self.algorithm]}
        if self.algorithm in _CURVES:
            curve, number, _ = _CURVES[self.algorithm]
            size = (curve.key_size + 7) // 8
            point = public.public_numbers()
            x, y = (n.to_bytes(size) for n in (point.x, point.y))
            return cbor2.dumps({1: 2, **head, -1: number, -2: x, -3: y})
        if self.algorithm in _LATTICES:
            return cbor2.dumps({1: 7, **head, -1: public.public_bytes_raw()})
        numbers = public.public_numbers()
        n, e = numbers.n.to_bytes(256), numbers.e.to_bytes(3)
        return cbor2.dumps({1: 3, **head, -1: n, -2: e})

    def sign(self, data):
        if self.algorithm in _CURVES:
            return self.private.sign(data, ec.ECDSA(_CURVES[self.algorithm][2]))
        if self.algorithm in _LATTICES:
            return self.private.sign(data)
        return self.private.sign(data, padding.PKCS1v15(), hashes.SHA256())


class Device:
    """Hold passkeys, and answer as the browser of an honest site would.

    `synced` devices share a passkey and do not count signatures.
    """

    def __init__(self, algorithms=("ES256",), *, synced=False):
        self.algorithms = algorithms
        self.synced = synced
        self.count = 0
        # By the id of the credential: its key and the handle of its user.
        self.held = {}

    def _flags(self, *, verified):
        flags = PRESENT | (VERIFIED if verified else 0)
        return flags | (SYNCABLE | SYNCED if self.synced else 0)

    def _data(self, rp_id, flags):
        self.count += not self.synced
        digest = hashlib.sha256(rp_id.encode()).digest()
        return digest + bytes([flags]) + self.count.to_bytes(4)

    @staticmethod
    def _client_data(kind, challenge, origin, more):
        data = {"type": kind, "challenge": challenge, "origin": origin, **more}
        return json.dumps(data).encode()

    def create(
        self,
        options,
        origin,
        *,
        rp_id=None,
        verified=True,
        credential_id=None,
        algorithm=None,
        kind="webauthn.create",
        challenge=None,
        **client_data,
    ):
        """Answer the options to add a passkey."""
        options = json.loads(options)
        wanted = [param["alg"] for param in options["pubKeyCredParams"]]
        if algorithm is None:
            mine = {ALGORITHMS[name]: name for name in self.algorithms}
            algorithm = next(mine[alg] for alg in wanted if alg in mine)
        credential_id = credential_id or secrets.token_bytes(32)
        key = _Key(algorithm)
        self.held[credential_id] = key, options["user"]["id"]
        flags = self._flags(verified=verified) | HAS_KEY
        data = self._data(rp_id or options["rp"]["id"], flags) + bytes(16)
        data += len(credential_id).to_bytes(2) + credential_id + key.cose()
        attestation = {"fmt": "none", "attStmt": {}, "authData": data}
        client = self._client_data(
            kind, challenge or options["challenge"], origin, client_data
        )
        return self._answer(
            credential_id,
            clientDataJSON=client,
            attestationObject=cbor2.dumps(attestation),
        )

    def get(
        self,
        options,
        origin,
        *,
        rp_id=None,
        verified=True,
        credential_id=None,
        handle=True,
        kind="webauthn.get",
        challenge=None,
        signed_by=None,
        **client_data,
    ):
        """Answer the options to prove who the user is."""
        options = json.loads(options)
        credential_id = credential_id or next(iter(self.held))
        key, user = self.held[credential_id]
        flags = self._flags(verified=verified)
        data = self._data(rp_id or options["rpId"], flags)
        client = self._client_data(
            kind, challenge or options["challenge"], origin, client_data
        )
        signer = signed_by or key
        fields = {
            "clientDataJSON": client,
            "authenticatorData": data,
            "signature": signer.sign(data + hashlib.sha256(client).digest()),
        }
        if handle:
            fields["userHandle"] = (
                base64url_to_bytes(user) if handle is True else handle
            )
        return self._answer(credential_id, **fields)

    @staticmethod
    def _answer(credential_id, **response):
        name = bytes_to_base64url(credential_id)
        fields = {key: bytes_to_base64url(value) for key, value in response.items()}
        return json.dumps(
            {
                "id": name,
                "rawId": name,
                "type": "public-key",
                "clientExtensionResults": {},
                "response": fields,
            }
        )

    @staticmethod
    def new_key(algorithm):
        """Return a key of no passkey, to sign with."""
        return _Key(algorithm)
