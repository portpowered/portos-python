"""DPoP: proofs verify with their public JWK and carry htm/htu/iat/jti/ath; nonce retries."""

from __future__ import annotations

import base64
import hashlib
import json
import urllib.parse

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

import portos
from portos import DPoP, OAuthClient, RefreshTokenAuth

ISSUER = "https://auth.test"


def b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def verify(proof: str) -> tuple[dict, dict]:
    """Verify an ES256 proof with the jwk in its own header; return (header, claims)."""
    h, c, sig = proof.split(".")
    header, claims = json.loads(b64d(h)), json.loads(b64d(c))
    jwk = header["jwk"]
    pub = ec.EllipticCurvePublicNumbers(
        int.from_bytes(b64d(jwk["x"]), "big"), int.from_bytes(b64d(jwk["y"]), "big"), ec.SECP256R1()
    ).public_key()
    raw = b64d(sig)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    pub.verify(der, f"{h}.{c}".encode(), ec.ECDSA(hashes.SHA256()))  # raises if invalid
    return header, claims


def test_proof_verifies_and_has_the_rfc_9449_claims(clock) -> None:
    dpop = DPoP(clock=clock)
    header, claims = verify(dpop.proof("get", "https://api.test/endpoints?type=LIGHT#x", access_token="at-1"))
    assert header["typ"] == "dpop+jwt" and header["alg"] == "ES256" and set(header["jwk"]) == {"kty", "crv", "x", "y"}
    assert claims["htm"] == "GET" and claims["htu"] == "https://api.test/endpoints" and claims["iat"] == int(clock.now)
    assert claims["ath"] == base64.urlsafe_b64encode(hashlib.sha256(b"at-1").digest()).rstrip(b"=").decode()
    _, again = verify(dpop.proof("GET", "https://api.test/endpoints"))
    assert again["jti"] != claims["jti"] and "ath" not in again
    assert len(dpop.thumbprint()) == 43 and dpop.thumbprint() in repr(dpop)


def test_token_request_carries_a_proof_and_retries_once_with_the_nonce(clock) -> None:
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        if len(seen) == 1:
            return httpx.Response(400, json={"error": "use_dpop_nonce"}, headers={"DPoP-Nonce": "n1"})
        return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt2", "token_type": "DPoP", "expires_in": 60})

    dpop = DPoP(clock=clock)
    client = OAuthClient("cli", issuer=ISSUER, dpop=dpop, transport=httpx.MockTransport(handler), clock=clock)
    tokens = client.refresh("rt1")
    assert tokens.is_dpop and len(seen) == 2
    _, first = verify(seen[0].headers["dpop"])
    _, second = verify(seen[1].headers["dpop"])
    assert first["htm"] == "POST" and first["htu"] == ISSUER + "/auth/token" and "nonce" not in first
    assert second["nonce"] == "n1" and second["jti"] != first["jti"]


def test_dpop_token_on_resource_requests_and_401_nonce_retry(make_client, clock) -> None:
    dpop = DPoP(clock=clock)
    calls: list[tuple[httpx.Request, dict[str, str]]] = []  # the retry reuses the request object: copy headers

    def handler(r: httpx.Request) -> httpx.Response:
        calls.append((r, dict(r.headers)))
        if r.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "at-d", "token_type": "DPoP", "expires_in": 3600})
        if len(calls) == 2:
            return httpx.Response(401, headers={"WWW-Authenticate": 'DPoP error="use_dpop_nonce"', "DPoP-Nonce": "rn"})
        return httpx.Response(200, json={"results": []})

    auth = RefreshTokenAuth("rt", client_id="cli", token_url=ISSUER + "/auth/token", dpop=dpop, clock=clock)
    client, _ = make_client(handler, access_token=None, auth=auth)
    client.endpoints.list_endpoints()
    (token_req, token_headers), (_, first), (_, retry) = calls
    assert token_headers["dpop"] and dict(urllib.parse.parse_qsl(token_req.content.decode()))["refresh_token"] == "rt"
    assert first["authorization"] == retry["authorization"] == "DPoP at-d"
    _, a = verify(first["dpop"])
    _, b = verify(retry["dpop"])
    assert a["htu"] == "https://api.test/endpoints" and a["ath"] == b["ath"] and "nonce" not in a and b["nonce"] == "rn"


def test_bearer_token_type_sends_no_proof(make_client, clock) -> None:
    # Port OS answers token_type Bearer today (only the refresh token is bound): no proof on API calls.
    client, rec = make_client(lambda r: httpx.Response(200, json={"results": []}), access_token=None,
                              auth=portos.BearerAuth("at", dpop=DPoP(clock=clock)))
    client.endpoints.list_endpoints()
    assert rec.requests[0].headers["authorization"] == "Bearer at" and "dpop" not in rec.requests[0].headers


def test_injected_key_is_used_and_private_members_never_leak(clock) -> None:
    inner = portos.generate_dpop_key()

    class Keyring:  # e.g. an HSM: only the public JWK and a sign() call
        public_jwk = {**inner.public_jwk, "d": "must-not-leak"}

        def sign(self, data: bytes) -> bytes:
            return inner.sign(data)

    header, _ = verify(DPoP(Keyring(), clock=clock).proof("POST", "https://auth.test/auth/token"))
    assert "d" not in header["jwk"]
    restored = portos.ECDPoPKey.from_pem(inner.private_pem())
    assert portos.jwk_thumbprint(restored.public_jwk) == portos.jwk_thumbprint(inner.public_jwk)
