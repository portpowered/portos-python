# Changelog

All notable changes to `portos` (PyPI). The SDK version is independent of the contract version
(`portos.CONTRACT_VERSION`).

## 0.2.1

### Fixed

- The README DPoP snippet (`dpop.key.private_pem()`) failed `mypy --strict` because `DPoP.key` is
  typed as the `DPoPKey` protocol. Added `DPoP.private_pem(password=None)`, which the README now
  uses; it raises `TypeError` for an injected key that cannot export itself. `DPoP.key` is unchanged.
- A test type-checks the README DPoP snippet with mypy so this cannot regress.

## 0.2.0

### Added

- OAuth clients `OAuthClient` and `AsyncOAuthClient`: authorization code with S256 PKCE
  (`create_authorization_request`, `complete_authorization`, `exchange_code`; `state` and RFC 9207
  `iss` are checked), `authorize_in_browser` with the `LoopbackRedirect` listener for desktop and
  CLI apps, device code (`start_device_authorization`, `poll_device_token`, honouring `interval`
  and `slow_down`), client credentials, refresh, revocation, and `discover()` from the
  authorization server metadata. Token requests go through the injected `httpx` client or transport.
- `ClientCredentialsAuth`, and `PortOS(client_id=..., client_secret=...)` as a shortcut for it.
- `RefreshTokenAuth.from_tokens(tokens, oauth)` to continue from an exchanged token set.
- DPoP (RFC 9449): `DPoP`, `ECDPoPKey`, `generate_dpop_key`, `jwk_thumbprint`, the `DPoPKey` protocol
  for your own keys (KMS, TPM), and `dpop=` on `RefreshTokenAuth`, `ClientCredentialsAuth`,
  `BearerAuth`, `OAuthClient` and `PortOS`. Proofs on token requests, and on API requests when the
  token type is `DPoP` (with `ath`); `use_dpop_nonce` is retried once. The device code flow makes a
  key automatically. Key generation needs the new `portos[dpop]` extra (`cryptography`).
- `Throttle(max_concurrent=..., requests_per_second=..., burst=...)`, off by default.
- `on_request` / `on_response` hooks with `RequestInfo` / `ResponseInfo`; `Authorization`, `DPoP`,
  `Cookie`, `Set-Cookie` and `Proxy-Authorization` are always redacted (`redact_headers`).
- `headers=` on the clients for default headers, `RequestOptions(idempotency_key=...)`, and
  `request_id_of(model)` for the response's `X-Request-ID`.
- `RetryPolicy` fields `max_attempts`, `multiplier`, `retryable_statuses` and `respect_retry_after`;
  `jitter` also accepts `True`/`False`.
- `AuthError` carries `status`, `error`, `error_description` and `request_id`.
- `PORTOS_TOKEN` is read when `PORTOS_ACCESS_TOKEN` is not set.
- `TokenSet.is_dpop` tells DPoP-bound tokens apart.

### Changed (behaviour)

- Retries: 3 attempts in all (as before), now configured as `RetryPolicy(max_attempts=3)`;
  `RetryPolicy(max_retries=n)` and `PortOS(max_retries=n)` still work and mean `n + 1` attempts.
- Retryable statuses are 429, 502, 503 and 504; 408 and 500 are no longer retried by default
  (`RetryPolicy(retryable_statuses=...)` brings them back).
- Requests that are neither idempotent in the contract nor carry an `Idempotency-Key` are no
  longer retried on 429 or 503 (connect failures still are). Authenticated writes still get an
  automatic `Idempotency-Key`, so they keep retrying.
- `RefreshTokenAuth` renews 60 s before expiry (was 30 s; `leeway=` sets it).

## 0.1.0

- First release: generated pydantic models for the Port OS contract, one method per REST operation,
  capability message builders, sync and async clients with retries, pagination, long-polled
  message requests and token refresh.
