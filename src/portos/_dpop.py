"""DPoP (RFC 9449): ES256 proof-of-possession proofs for token and resource requests.

The private key never leaves its :class:`DPoPKey`; proofs, keys and tokens are never logged.
Key generation needs the ``cryptography`` package (``pip install 'portos[dpop]'``); a key you
implement yourself (an HSM, a keyring, a cloud KMS) needs nothing extra.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import typing as _t

import httpx

__all__ = ["DPoP", "DPoPKey", "ECDPoPKey", "generate_dpop_key", "jwk_thumbprint"]

ALG = "ES256"
_PUBLIC_MEMBERS = ("kty", "crv", "x", "y")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@_t.runtime_checkable
class DPoPKey(_t.Protocol):
    """An ES256 (P-256) signing key for DPoP proofs.

    Implement it to keep the private key in an HSM, a keyring or a cloud KMS.
    """

    @property
    def public_jwk(self) -> _t.Mapping[str, str]:
        """The public key as a JWK: ``{"kty": "EC", "crv": "P-256", "x": ..., "y": ...}``."""
        ...

    def sign(self, data: bytes) -> bytes:
        """ES256 signature of ``data``: the raw 64-byte ``r || s`` (JWS form, not DER)."""
        ...


def _require_cryptography() -> _t.Any:
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise ImportError(
            "generating a DPoP key needs the 'cryptography' package: pip install 'portos[dpop]' "
            "(or pass your own DPoPKey implementation)"
        ) from exc
    return ec


class ECDPoPKey:
    """A P-256 key held in memory by ``cryptography`` (``pip install 'portos[dpop]'``)."""

    def __init__(self, private_key: _t.Any) -> None:
        ec = _require_cryptography()
        if not isinstance(private_key, ec.EllipticCurvePrivateKey) or private_key.curve.name != "secp256r1":
            raise TypeError("ECDPoPKey needs a P-256 (secp256r1) private key")
        self._key = private_key
        numbers = private_key.public_key().public_numbers()
        self._jwk = {
            "kty": "EC",
            "crv": "P-256",
            "x": b64url(numbers.x.to_bytes(32, "big")),
            "y": b64url(numbers.y.to_bytes(32, "big")),
        }

    @classmethod
    def generate(cls) -> ECDPoPKey:
        ec = _require_cryptography()
        return cls(ec.generate_private_key(ec.SECP256R1()))

    @classmethod
    def from_pem(cls, pem: bytes, password: bytes | None = None) -> ECDPoPKey:
        """Load a PKCS#8 PEM private key (for example one you stored with :meth:`private_pem`)."""
        _require_cryptography()
        from cryptography.hazmat.primitives.serialization import load_pem_private_key

        return cls(load_pem_private_key(pem, password=password))

    def private_pem(self, password: bytes | None = None) -> bytes:
        """The private key as PKCS#8 PEM, to persist it yourself (encrypted when ``password`` is set)."""
        from cryptography.hazmat.primitives import serialization

        enc: _t.Any = (
            serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
        )
        return bytes(self._key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, enc))

    @property
    def public_jwk(self) -> _t.Mapping[str, str]:
        return dict(self._jwk)

    def sign(self, data: bytes) -> bytes:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

        r, s = decode_dss_signature(self._key.sign(data, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")

    def __repr__(self) -> str:
        return f"ECDPoPKey(thumbprint={jwk_thumbprint(self._jwk)!r})"


def generate_dpop_key() -> ECDPoPKey:
    """A new in-memory P-256 key (needs ``pip install 'portos[dpop]'``)."""
    return ECDPoPKey.generate()


def _public(jwk: _t.Mapping[str, str]) -> dict[str, str]:
    missing = [m for m in _PUBLIC_MEMBERS if not jwk.get(m)]
    if missing or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise ValueError(f"a DPoP key must be an EC P-256 JWK (missing or wrong: {missing or 'kty/crv'})")
    return {m: str(jwk[m]) for m in _PUBLIC_MEMBERS}  # never the private "d"


def jwk_thumbprint(jwk: _t.Mapping[str, str]) -> str:
    """RFC 7638 SHA-256 thumbprint of an EC public JWK (base64url)."""
    canonical = json.dumps(_public(jwk), separators=(",", ":"), sort_keys=True)
    return b64url(hashlib.sha256(canonical.encode()).digest())


def _origin(url: httpx.URL) -> str:
    return f"{url.scheme}://{url.netloc.decode('ascii')}"


class DPoP:
    """Builds DPoP proofs with one key and remembers each server's ``DPoP-Nonce``.

    Args:
        key: the signing key; default a new in-memory P-256 key (needs ``portos[dpop]``).
        clock: seconds since the epoch, for ``iat`` (tests inject a fake one).
        new_jti: unique proof ids; default 16 random bytes, base64url.

    Pass the same ``DPoP`` to the OAuth client and its credential so token requests and
    resource requests prove the same key.
    """

    def __init__(
        self,
        key: DPoPKey | None = None,
        *,
        clock: _t.Callable[[], float] = time.time,
        new_jti: _t.Callable[[], str] | None = None,
    ) -> None:
        self.key: DPoPKey = key if key is not None else generate_dpop_key()
        self._jwk = _public(self.key.public_jwk)
        self._clock = clock
        self._new_jti = new_jti or (lambda: b64url(secrets.token_bytes(16)))
        self._nonces: dict[str, str] = {}
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"DPoP(thumbprint={self.thumbprint()!r})"

    @property
    def public_jwk(self) -> dict[str, str]:
        return dict(self._jwk)

    def private_pem(self, password: bytes | None = None) -> bytes:
        """The private key as PKCS#8 PEM, to persist it yourself (encrypted when ``password`` is set).

        Only keys that can export themselves (the default :class:`ECDPoPKey`) support this; a key
        you injected (KMS, TPM) raises ``TypeError``.
        """
        export = getattr(self.key, "private_pem", None)
        if export is None:
            raise TypeError("this DPoP key cannot export its private key")
        return bytes(export(password))

    def thumbprint(self) -> str:
        """RFC 7638 thumbprint of the public key (the ``jkt`` tokens are bound to)."""
        return jwk_thumbprint(self._jwk)

    def nonce(self, url: str | httpx.URL) -> str | None:
        """The last ``DPoP-Nonce`` the server at ``url``'s origin sent, if any."""
        with self._lock:
            return self._nonces.get(_origin(httpx.URL(str(url))))

    def update_nonce(self, response: httpx.Response) -> bool:
        """Store the response's ``DPoP-Nonce`` for its origin; True when it changed."""
        value = response.headers.get("dpop-nonce")
        if not value:
            return False
        origin = _origin(response.request.url)
        with self._lock:
            changed = self._nonces.get(origin) != value
            self._nonces[origin] = value
        return changed

    def proof(self, method: str, url: str | httpx.URL, *, access_token: str | None = None, nonce: str | None = None) -> str:
        """A signed proof JWT for one request.

        ``htu`` is the URL without query and fragment; ``ath`` (the base64url SHA-256 of the
        access token) is added for resource requests; ``nonce`` defaults to the stored one.
        """
        u = httpx.URL(str(url))
        htu = str(u.copy_with(query=None, fragment=None))
        claims: dict[str, _t.Any] = {"htm": method.upper(), "htu": htu, "iat": int(self._clock()), "jti": self._new_jti()}
        if access_token is not None:
            claims["ath"] = b64url(hashlib.sha256(access_token.encode("ascii")).digest())
        nonce = nonce if nonce is not None else self.nonce(u)
        if nonce:
            claims["nonce"] = nonce
        header = {"typ": "dpop+jwt", "alg": ALG, "jwk": self._jwk}
        signing_input = (
            b64url(json.dumps(header, separators=(",", ":")).encode()) + "." + b64url(json.dumps(claims, separators=(",", ":")).encode())
        )
        signature = self.key.sign(signing_input.encode("ascii"))
        if len(signature) != 64:
            raise ValueError("DPoPKey.sign must return the raw 64-byte r||s signature")
        return signing_input + "." + b64url(signature)


def needs_nonce(response: httpx.Response) -> bool:
    """A resource 401 asking for a fresh DPoP nonce (``WWW-Authenticate: DPoP error="use_dpop_nonce"``)."""
    if response.status_code != 401:
        return False
    challenge = response.headers.get("www-authenticate", "")
    return challenge.lower().startswith("dpop") and "use_dpop_nonce" in challenge
