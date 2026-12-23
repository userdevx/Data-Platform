"""Protected domain signing keys for DataWorc.

Private keys remain in the existing credential infrastructure.
Provisioning never overwrites an existing selector.

Production activation and DNS publication are separate
administrative operations.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time

from dataclasses import dataclass

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.restricted_keys import (
    ACCOUNT,
    SERVICE,
    RestrictedKeyManager,
)

from engine.communication.email.native_dkim import (
    NativeDKIMError,
    NativeDKIMSigner,
    _dns_name,
)


KEY_PREFIX = "dkim_rsa_v1_"
MAX_SECRET_BYTES = 8192
ALGORITHM = "rsa-sha256"
ED25519_ALGORITHM = "ed25519-sha256"

# Retain existing credential identities so that RSA keys
# remain accessible and selectors cannot be reused.



class NativeDKIMKeyError(RuntimeError):
    """DKIM key management operation failed."""


class DKIMKeyAlreadyExistsError(NativeDKIMKeyError):
    """An existing selector must never be overwritten."""


class DKIMKeyNotFoundError(NativeDKIMKeyError):
    """The requested signing key has not been provisioned."""


@dataclass(frozen=True)
class DKIMPublicKey:
    domain: str
    selector: str
    algorithm: str
    key_bits: int
    fingerprint: str
    created_at: int
    dns_name: str
    dns_record: str


def _unique_object(pairs):

    result = {}

    for key, value in pairs:

        if key in result:

            raise ValueError(
                "Duplicate credential field"
            )

        result[key] = value

    return result


class NativeDKIMKeyManager:
    """Reuse the existing account keyring and provisioning lock."""

    VERSION = 1

    def __init__(
        self,
        account: str = ACCOUNT,
    ):

        self._account = account

        self._coordinator = RestrictedKeyManager(
            account
        )

        self._signer = NativeDKIMSigner()

    @staticmethod
    def _identity(domain, selector):

        domain = _dns_name(
            domain,
            domain=True,
        )

        selector = _dns_name(selector)

        dns_name = (
            f"{selector}._domainkey.{domain}."
        )

        if len(dns_name) > 254:

            raise NativeDKIMError(
                "Invalid DKIM DNS identity"
            )

        return domain, selector, dns_name

    @classmethod
    def credential_name(cls, domain, selector):

        domain, selector, _ = cls._identity(
            domain,
            selector,
        )

        identity = (
            domain + "\0" + selector
        ).encode("ascii")

        return (
            KEY_PREFIX
            + hashlib.sha256(identity).hexdigest()
        )

    def _store(self, domain, selector):

        name = self.credential_name(
            domain,
            selector,
        )

        store = KeyringCredentialStore(
            service=SERVICE,
            keys=frozenset({name}),
        )

        return store, name

    @staticmethod
    def _fingerprint(key):

        public = key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )

        return hashlib.sha256(
            public
        ).hexdigest()

    def _public_info(
        self,
        domain,
        selector,
        key,
        created_at,
    ):

        domain, selector, dns_name = self._identity(
            domain,
            selector,
        )

        return DKIMPublicKey(
            domain=domain,
            selector=selector,
            algorithm=(
                ED25519_ALGORITHM
                if isinstance(key, ed25519.Ed25519PrivateKey)
                else ALGORITHM
            ),
            key_bits=(
                256
                if isinstance(key, ed25519.Ed25519PrivateKey)
                else key.key_size
            ),
            fingerprint=self._fingerprint(key),
            created_at=created_at,
            dns_name=dns_name,
            dns_record=self._signer.public_dns_record(
                key
            ),
        )

    def _read(self, domain, selector):

        domain, selector, _ = self._identity(
            domain,
            selector,
        )

        store, name = self._store(
            domain,
            selector,
        )

        try:

            raw = store.get(
                account=self._account,
                key=name,
            )

        except CredentialNotFoundError:

            raise DKIMKeyNotFoundError(
                "DKIM signing key unavailable"
            ) from None

        except Exception:

            raise NativeDKIMKeyError(
                "DKIM credential retrieval failed"
            ) from None

        try:

            if (
                type(raw) is not str
                or not raw.isascii()
                or len(raw) > MAX_SECRET_BYTES
            ):

                raise ValueError(
                    "Invalid credential encoding"
                )

            value = json.loads(
                raw,
                object_pairs_hook=_unique_object,
            )

            if type(value) is not dict:

                raise ValueError(
                    "Invalid credential type"
                )

            if set(value) != {
                "version",
                "account",
                "domain",
                "selector",
                "algorithm",
                "created_at",
                "fingerprint",
                "private_key",
            }:

                raise ValueError(
                    "Invalid credential structure"
                )

            if (
                type(value["version"]) is not int
                or value["version"] != self.VERSION
                or value["account"] != self._account
                or value["domain"] != domain
                or value["selector"] != selector
                or value["algorithm"] not in (
                    ALGORITHM,
                    ED25519_ALGORITHM,
                )
                or type(value["created_at"]) is not int
                or value["created_at"] <= 0
                or type(value["fingerprint"]) is not str
                or type(value["private_key"]) is not str
            ):

                raise ValueError(
                    "Invalid credential metadata"
                )

            material = base64.b64decode(
                value["private_key"],
                validate=True,
            )

            if (
                base64.b64encode(material).decode("ascii")
                != value["private_key"]
            ):

                raise ValueError(
                    "Invalid private key encoding"
                )

            key = serialization.load_der_private_key(
                material,
                password=None,
            )

            self._signer._validate_key(key)

            actual_algorithm = (
                ED25519_ALGORITHM
                if isinstance(key, ed25519.Ed25519PrivateKey)
                else ALGORITHM
            )

            if value["algorithm"] != actual_algorithm:
                raise ValueError("Stored key algorithm mismatch")

            if not secrets.compare_digest(
                self._fingerprint(key),
                value["fingerprint"],
            ):

                raise ValueError(
                    "Public key fingerprint mismatch"
                )

            info = self._public_info(
                domain,
                selector,
                key,
                value["created_at"],
            )

            return key, info

        except Exception:

            raise NativeDKIMKeyError(
                "Stored DKIM credential is invalid"
            ) from None

    def provision(
        self,
        domain: str,
        selector: str,
        *,
        key_bits: int = 2048,
        algorithm: str = ALGORITHM,
    ) -> DKIMPublicKey:

        domain, selector, _ = self._identity(
            domain,
            selector,
        )

        sizes = {
            ALGORITHM: (2048, 3072, 4096),
            ED25519_ALGORITHM: (256,),
        }

        if (
            type(algorithm) is not str
            or algorithm not in sizes
            or type(key_bits) is not int
            or key_bits not in sizes[algorithm]
        ):
            raise NativeDKIMKeyError(
                "Unsupported DKIM algorithm or key size"
            )

        store, name = self._store(
            domain,
            selector,
        )

        with self._coordinator._provisioning_lock():

            try:

                store.get(
                    account=self._account,
                    key=name,
                )

            except CredentialNotFoundError:

                pass

            except Exception:

                raise NativeDKIMKeyError(
                    "Unable to verify existing selector state"
                ) from None

            else:

                raise DKIMKeyAlreadyExistsError(
                    "Signing selector already exists"
                )

            if algorithm == ED25519_ALGORITHM:
                key = ed25519.Ed25519PrivateKey.generate()

            else:
                key = rsa.generate_private_key(
                    public_exponent=65537,
                    key_size=key_bits,
                )

            self._signer._validate_key(key)

            material = key.private_bytes(
                serialization.Encoding.DER,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )

            created_at = int(time.time())

            info = self._public_info(
                domain,
                selector,
                key,
                created_at,
            )

            value = {
                "version": self.VERSION,
                "account": self._account,
                "domain": domain,
                "selector": selector,
                "algorithm": info.algorithm,
                "created_at": created_at,
                "fingerprint": info.fingerprint,
                "private_key": base64.b64encode(
                    material
                ).decode("ascii"),
            }

            encoded = json.dumps(
                value,
                sort_keys=True,
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            )

            if len(encoded) > MAX_SECRET_BYTES:

                raise NativeDKIMKeyError(
                    "DKIM credential exceeds storage policy"
                )

            try:

                store.set(
                    account=self._account,
                    key=name,
                    secret=encoded,
                )

            except Exception:

                raise NativeDKIMKeyError(
                    "DKIM credential persistence failed"
                ) from None

            _, persisted = self._read(
                domain,
                selector,
            )

            if persisted != info:

                raise NativeDKIMKeyError(
                    "DKIM credential readback mismatch"
                )

            return persisted

    def describe(
        self,
        domain: str,
        selector: str,
    ) -> DKIMPublicKey:
        """Return public metadata only."""

        _, info = self._read(
            domain,
            selector,
        )

        return info

    def sign(
        self,
        raw: bytes,
        *,
        domain: str,
        selector: str,
    ) -> bytes:
        """Sign through the protected credential boundary.

        This is a trusted internal operation. It does not
        publish DNS or select an active production selector.
        """

        key, info = self._read(
            domain,
            selector,
        )

        return self._signer.sign(
            raw,
            domain=info.domain,
            selector=info.selector,
            key=key,
        )
