# OWASP ASVS 4.0 Level 1 Review — Station Authentication & Session Management (V2 & V3)

> **Status:** AS-IS (v0.10.0 Phase 3) • **Date:** 2026-12-09 • **Reference:** [ADR-0034](../adr/0034-authentication-and-authorization.md)

This document records the written review of the Silvasonic Station API (`services/api`) authentication and session management implementation against **OWASP ASVS 4.0.3 Level 1**, chapters **V2 (Authentication)** and **V3 (Session Management)**, as required to close `v0.10.0` Phase 3.

---

## 1. Scope & Architecture Summary

- **Target:** Local Station API (`services/api`), SQLite schema `0003_auth.sql` (`users`, `sessions`, `api_tokens`, `auth_throttle`, `audit_log`), and Controller seeder (`services/controller/src/silvasonic/controller/seeder.py`, default credentials retired).
- **Authentication mechanisms:**
  - Interactive browsers: server-side opaque 256-bit session cookie (`__Host-Http-silvasonic_session` on HTTPS; `silvasonic_session` on plain HTTP until ADR-0035 HTTPS lands).
  - Scripts, automation, and local `fleet-agent`: revocable `sst_` Bearer API tokens (32 random bytes, SHA-256 hashed at rest, optional expiry and read-only scope).
  - First-boot claim: `POST /api/v1/setup` with a per-unit `0600` setup code file (`409 setup_completed` once spent).
- **Authorization:** Three extensible string-enum roles (`viewer` < `operator` < `admin`) enforced declaratively per `x-required-role` in `docs/api/openapi.yaml`, plus `session_required` on user/role/password/token-creation mutations.
- **Cryptographic primitives:** Exclusively `argon2-cffi` (Argon2id), `secrets.token_bytes`, `hashlib.sha256`, and `hmac.compare_digest`, enforced by static AST guard (`services/api/tests/unit/test_crypto_guard.py`).

---

## 2. Chapter V2: Authentication (ASVS 4.0 Level 1)

| ASVS ID | Requirement (Summary) | Status | Implementation & Evidence |
| --- | --- | --- | --- |
| **V2.1.1** | Passwords at least 12 characters in length. | **Pass** | `PASSWORD_MIN_LENGTH = 12` in `auth_crypto.py` and `min_length=12` in `core.schemas.api`. Tested in `test_crypto_guard.py` and `test_auth_and_roles.py`. |
| **V2.1.2** | Passwords of at least 64 characters permitted. | **Pass** | `PASSWORD_MAX_LENGTH = 256` in `auth_crypto.py` and `openapi.yaml`. |
| **V2.1.3** | No password truncation; consecutive spaces permitted. | **Pass** | Passwords are passed verbatim to Argon2id without truncation or space stripping. |
| **V2.1.4** | Any printable Unicode character permitted. | **Pass** | No character-class filter; Unicode and spaces tested in `test_crypto_guard.py`. |
| **V2.1.5** | Users can change their password. | **Pass** | `PUT /api/v1/auth/password` requires current password and an interactive session (`session_required`), and revokes all other sessions of the user. |
| **V2.1.6** | Password change requires current and new password. | **Pass** | `PasswordChange` schema requires both `current_password` and `new_password`; current password verified via Argon2id before updating. |
| **V2.1.7** | Passwords checked against breached/common password list. | **Pass** | `COMMON_PASSWORDS` blocklist + single-character repetition and username equality checks in `validate_password_policy()` (`auth_crypto.py`). |
| **V2.1.8** | Password strength meter (client-side). | **N/A (API)** | Server-side API returns structured `422 validation_failed` codes (`password_too_short`, `password_too_weak`); dashboard UI renders feedback. |
| **V2.1.9** | No password composition rules (uppercase/digit/symbol). | **Pass** | Explicitly no composition rules (ADR-0034 §2); tested with all-lowercase passwords in `test_crypto_guard.py`. |
| **V2.1.10** | No periodic credential rotation or password history rules. | **Pass** | No forced password expiry or rotation implemented. |
| **V2.1.11** | Paste functionality permitted (client-side). | **N/A (API)** | Client UI concern; no server-side restriction. |
| **V2.1.12** | Unicode normalization applied consistently. | **Pass** | Raw UTF-8 password bytes hashed consistently via `argon2-cffi`. |
| **V2.2.1** | Anti-automation / brute-force throttling on authentication. | **Pass** | Sliding-window throttle (`auth_throttle.py`, `auth_throttle` table) across three SHA-256 hashed keys (`account_device`: 5/15m, `account`: 10/15m, trusted-proxy `ip`: 20/15m) with `429 rate_limited` + `Retry-After`. Covers both `POST /auth/login` and `POST /setup`. |
| **V2.2.2** | Weak authenticators (e.g. security questions, SMS) not used. | **Pass** | No security questions, no SMS 2FA (explicitly excluded by ADR-0034). |
| **V2.2.3** | Notification of account updates / recovery. | **N/A (Offline)** | Local offline station has no e-mail service; all auth/account changes are recorded in `audit_log` (`GET /audit-log`). |
| **V2.4.1** | Passwords stored in a form resistant to offline cracking (Argon2id). | **Pass** | `argon2.PasswordHasher(type=Type.ID)` (`argon2-cffi`); static AST test (`test_crypto_guard.py`) forbids `md5`, `sha1`, `bcrypt`, `pbkdf2_hmac`, `crypt`. |
| **V2.5.1–V2.5.6** | Credential recovery. | **Pass (Local)** | No e-mail recovery or hint mechanism to hijack; recovery is physical/console-local on the station (ADR-0034 §2). |
| **V2.7.x / V2.8.x** | Out-of-band / TOTP authenticators. | **Deferred** | Planned (`/auth/totp`, `x-maturity: planned`); `GET /info` advertises `auth_methods: ["password"]`. Known gap vs NIST 15-char single-factor documented in ADR-0034 §4. |
| **V2.9.x / V2.10.x** | Service authentication & no default credentials. | **Pass** | Default `admin`/`1234` retired from `config/defaults.yml` and `seeder.py`. Local `fleet-agent` receives a fresh, startup-issued, station-owned `viewer` token in tmpfs (`0600`, ADR-0034 §5.2). |

### Account Enumeration & Caching (V2 Hardening)

- Unknown usernames and inactive accounts execute one dummy Argon2id verification (`verify_dummy_password()`) and return the exact same `401 invalid_credentials` response body as wrong passwords.
- `NoStoreAuthMiddleware` attaches `Cache-Control: no-store` to every `/api/v1/setup` and `/api/v1/auth/*` response (including error responses).

---

## 3. Chapter V3: Session Management (ASVS 4.0 Level 1)

| ASVS ID | Requirement (Summary) | Status | Implementation & Evidence |
| --- | --- | --- | --- |
| **V3.1.1** | Session tokens never appear in URLs or logs. | **Pass** | Session tokens travel exclusively in `HttpOnly` cookies; API tokens travel exclusively in `Authorization: Bearer` headers. Audit log redacts any secret-like keys. |
| **V3.2.1** | New session token generated upon authentication. | **Pass** | `POST /auth/login` and `POST /setup` always generate a fresh 256-bit random session token (`generate_session_token()`). |
| **V3.2.2** | Session tokens possess at least 64 bits of entropy. | **Pass** | 256 bits (`secrets.token_bytes(32)`) for session tokens, API tokens, and `silvasonic_device` cookies. |
| **V3.2.3** | Session tokens stored securely (not in `localStorage`). | **Pass** | Server-side opaque session stored in `HttpOnly` cookie; database stores only the SHA-256 hex digest. |
| **V3.3.1** | Logout and expiration invalidate the session on the server. | **Pass** | `POST /auth/logout` and `DELETE /auth/sessions/{session_id}` delete the `sessions` row server-side and clear the cookie. |
| **V3.3.2** | Idle session timeout enforced. | **Pass** | 14-day idle timeout (`SESSION_IDLE_TTL = timedelta(days=14)`) checked on every request via `effective_session_expiry()`. |
| **V3.3.3** | Password change and deactivation terminate sessions. | **Pass** | `PUT /auth/password` deletes all other sessions; `PATCH /users/{user_id}` (`active: false` or `password` reset) deletes all sessions of the user; `DELETE /users/{user_id}` cascades sessions and tokens. |
| **V3.3.4** | Users can view and terminate their active sessions. | **Pass** | `GET /auth/sessions` lists active sessions; `DELETE /auth/sessions/{session_id}` revokes own sessions (or any session for `admin`). |
| **V3.4.1** | Cookie-based session tokens have the `Secure` attribute. | **Conditional Pass** | On HTTPS (direct or via trusted proxy `X-Forwarded-Proto: https`), `__Host-Http-silvasonic_session` is set with `Secure; HttpOnly; SameSite=Strict; Path=/`. On plain HTTP before ADR-0035 (v0.12.0), `silvasonic_session` is set without `Secure` per accepted ADR-0034 §5.3; removed once plain HTTP redirects to HTTPS in v0.12.0. |
| **V3.4.2** | Cookie-based session tokens have the `HttpOnly` attribute. | **Pass** | Both session cookies and `silvasonic_device` carry `HttpOnly=True`. |
| **V3.4.3** | Cookie-based session tokens use `SameSite` attribute. | **Pass** | Session cookies use `SameSite=Strict`; `silvasonic_device` uses `SameSite=Lax`. |
| **V3.4.4** | `__Host-` cookie prefix used where HTTPS is active. | **Pass** | `__Host-Http-silvasonic_session` with `Secure`, `Path=/`, and no `Domain` attribute on HTTPS. |
| **V3.4.5** | Cookie `Path` scoped appropriately. | **Pass** | `Path=/` (required by `__Host-` prefix; same-origin station API + dashboard). |
| **V3.5.x** | Token-based / CSRF defence for cookie sessions. | **Pass** | Unsafe methods (`POST`, `PUT`, `PATCH`, `DELETE`) on cookie-authenticated requests require `X-Silvasonic-Csrf: 1` plus `Sec-Fetch-Site` (`same-origin`/`none`) and `Origin` checks (`403 csrf_rejected`); Bearer tokens carry no ambient credentials and are exempt. |
| **V3.7.1** | Re-authentication / interactive session for sensitive actions. | **Pass** | `PUT /auth/password` requires current password + interactive session; `POST /auth/tokens`, `POST /users`, `PATCH /users/{id}`, `DELETE /users/{id}` enforce `session_required` (personal API tokens rejected with `403 session_required`). |

---

## 4. Residual Risks & Follow-Ups

1. **Plain-HTTP session cookie fallback (ADR-0034 §5.3):** Until ADR-0035 (v0.12.0) provides HTTPS on every local station hostname, plain HTTP uses `silvasonic_session` without `Secure`. Once v0.12.0 redirects HTTP to HTTPS, the non-`Secure` branch is retired.
2. **Single-factor password length (12 chars vs NIST SP 800-63B-4 15 chars):** Documented in ADR-0034 §4; closed when optional local TOTP (`/auth/totp`) or Passkeys are added.
3. **Absolute session timeout:** Enforced at 90 days (`SESSION_ABSOLUTE_TTL`), suitable for a local field/home appliance.

## 5. Verification Evidence

- Static cryptographic guard & password policy: `services/api/tests/unit/test_crypto_guard.py`
- Declarative `x-required-role` & `session_required` contract parity: `services/api/tests/unit/test_auth_policy.py`
- End-to-end SQLite integration suite (setup, login, cookies, throttling, CSRF, sessions, tokens, roles, users CRUD, audit log, fleet-agent token issuance): `services/api/tests/integration/test_auth_and_roles.py`
- Default credentials retirement: `services/controller/tests/unit/test_seeder.py`, `services/controller/tests/integration/test_seeder.py`
