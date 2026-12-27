"""Fleet administration listener HTTP client (ADR-0057 §2.7, chief_1 R7).

Standard library only (Python 3.12+). Communicates with the fleet server's
administration listener over ``http.client`` without ever following redirects,
sends ``X-Silvasonic-Csrf: 1`` on every changing request, never logs headers or
bodies of responses carrying a minted station token, and distinguishes
registration conflicts (``409``) from unreachable or legacy servers
(connection failure, ``404``, or ``405`` -> ``token: pending``).
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import ssl
import urllib.parse
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from _provision.secrets import SecretRedactor, sanitize_terminal_text

#: Environment variable holding the fleet administration listener base URL (never in batch TOML).
FLEET_ADMIN_URL_ENV_VAR: str = "SILVASONIC_FLEET_ADMIN_URL"

#: CSRF header required by ``central/fleet`` on every changing administration request.
CSRF_HEADER_NAME: str = "X-Silvasonic-Csrf"
CSRF_HEADER_VALUE: str = "1"

#: API version prefix of the fleet contract.
FLEET_API_PREFIX: str = "/api/v1"

#: Default per-request HTTP timeout in seconds.
DEFAULT_TIMEOUT_S: float = 15.0

#: Transport callable ``(method, url, headers, body, timeout_s) -> (status, headers, body)``.
HttpTransport = Callable[
    [str, str, Mapping[str, str], bytes | None, float],
    tuple[int, Mapping[str, str], bytes],
]


class FleetError(RuntimeError):
    """Base error for fleet administration listener requests."""


class FleetUnavailableError(FleetError):
    """Raised when the fleet server is unreachable, fails TLS, or lacks registration (404/405)."""

    def __init__(self, message: str, *, reason_kind: str = "unreachable") -> None:
        """Record the coarse unavailability category (*reason_kind*) and message."""
        self.reason_kind = reason_kind
        super().__init__(message)


class FleetRedirectError(FleetError):
    """Raised when the fleet server responds with a 3xx redirect (never followed)."""


class FleetAuthError(FleetError):
    """Raised when the fleet server refuses authentication or authorization (401/403)."""

    def __init__(self, status_code: int, message: str, *, code: str | None = None) -> None:
        """Record status code, optional problem code, and sanitized reason."""
        self.status_code = status_code
        self.code = code
        super().__init__(message)


class FleetNotFoundError(FleetError):
    """Raised when a target resource does not exist on the fleet server (404)."""


class FleetConflictError(FleetError):
    """Raised when ``PUT /stations/{station_id}`` or token creation returns HTTP 409."""

    def __init__(self, status_code: int, message: str, *, code: str | None = None) -> None:
        """Record status code, optional problem code, and server reason."""
        self.status_code = status_code
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class MintedToken:
    """Station token minted by ``POST /api/v1/station-tokens`` (secret never shown in repr)."""

    token_id: str
    token_prefix: str
    station_id: str
    token_secret: str

    def __repr__(self) -> str:
        """Never render the token secret in ``repr``."""
        return (
            f"MintedToken(token_id={self.token_id!r}, token_prefix={self.token_prefix!r}, "
            f"station_id={self.station_id!r}, token_secret='[REDACTED]')"
        )


def _is_loopback_host(hostname: str) -> bool:
    """Return True iff *hostname* is ``localhost`` or an IPv4/IPv6 loopback address."""
    host = hostname.strip().lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_fleet_admin_url(
    cli_url: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve and validate the fleet administration listener URL from CLI or environment."""
    raw = cli_url
    if raw is None:
        source_env = os.environ if env is None else env
        env_val = source_env.get(FLEET_ADMIN_URL_ENV_VAR, "").strip()
        raw = env_val if env_val else None
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise FleetError("fleet administration URL must not contain whitespace or control chars")
    parts = urllib.parse.urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        raise FleetError(
            "fleet administration URL must use https:// (or http:// for a loopback host)"
        )
    if scheme == "http" and not _is_loopback_host(parts.hostname):
        raise FleetError(
            f"fleet administration URL must use https:// for non-loopback host "
            f"{parts.hostname!r} (http:// is accepted only for loopback hosts)"
        )
    if parts.username is not None or parts.password is not None:
        raise FleetError("fleet administration URL must not embed credentials")
    if parts.query or parts.fragment:
        raise FleetError("fleet administration URL must not contain query parameters or fragments")
    return cleaned.rstrip("/")


def _transport_error(exc: BaseException) -> FleetUnavailableError:
    """Wrap a low-level transport/TLS exception with terminal-sanitized peer text (R1)."""
    detail = sanitize_terminal_text(str(exc))
    if isinstance(exc, ssl.SSLCertVerificationError):
        return FleetUnavailableError(
            f"fleet administration listener TLS certificate refused ({exc.__class__.__name__}: "
            f"{detail})",
            reason_kind="certificate_refused",
        )
    if isinstance(exc, ssl.SSLError):
        return FleetUnavailableError(
            f"fleet administration listener TLS handshake/protocol error "
            f"({exc.__class__.__name__}: {detail})",
            reason_kind="tls_error",
        )
    return FleetUnavailableError(
        f"fleet administration listener unreachable ({exc.__class__.__name__}: {detail})",
        reason_kind="unreachable",
    )


def _stdlib_http_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout_s: float,
) -> tuple[int, Mapping[str, str], bytes]:
    """Send one HTTP/HTTPS request via ``http.client`` without ever following redirects."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    if not host:
        raise FleetError(f"invalid URL without host: {url!r}")
    port = parts.port
    target_path = parts.path or "/"
    if parts.query:
        target_path = f"{target_path}?{parts.query}"

    conn: http.client.HTTPConnection
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(
            host,
            port=port,
            timeout=timeout_s,
            context=ssl.create_default_context(),
        )
    elif parts.scheme == "http":
        conn = http.client.HTTPConnection(host, port=port, timeout=timeout_s)
    else:
        raise FleetError(f"unsupported scheme {parts.scheme!r} for fleet administration listener")

    try:
        conn.request(method, target_path, body=body, headers=dict(headers))
        resp = conn.getresponse()
        resp_body = resp.read()
        resp_headers = dict(resp.getheaders())
        return resp.status, resp_headers, resp_body
    except (ssl.SSLError, OSError, http.client.HTTPException, TimeoutError) as exc:
        raise _transport_error(exc) from exc
    finally:
        conn.close()


def _extract_problem_reason(
    raw_body: bytes, *, status: int, redactor: SecretRedactor
) -> tuple[str | None, str]:
    """Parse RFC 7807 ``detail`` and ``code`` safely without ever echoing secrets."""
    try:
        doc = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, f"HTTP {status}"
    if not isinstance(doc, dict):
        return None, f"HTTP {status}"
    raw_code = doc.get("code") if isinstance(doc.get("code"), str) else None
    code = sanitize_terminal_text(redactor.redact(raw_code)) if raw_code is not None else None
    detail = doc.get("detail") if isinstance(doc.get("detail"), str) else None
    title = doc.get("title") if isinstance(doc.get("title"), str) else None
    text = detail or title or f"HTTP {status}"
    return code, sanitize_terminal_text(redactor.redact(text))


class FleetAdminClient:
    """Client for ``PUT /stations/{id}``, ``POST /station-tokens``, and ``DELETE``."""

    def __init__(
        self,
        admin_url: str,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        redactor: SecretRedactor | None = None,
        transport: HttpTransport | None = None,
    ) -> None:
        """Configure the fleet administration client for *admin_url*."""
        validated = resolve_fleet_admin_url(admin_url)
        if validated is None:
            raise FleetError("fleet administration URL must not be empty")
        self.base_url: str = validated.removesuffix(FLEET_API_PREFIX)
        self.timeout_s: float = timeout_s
        self.redactor: SecretRedactor = redactor if redactor is not None else SecretRedactor()
        self._transport: HttpTransport = (
            transport if transport is not None else _stdlib_http_transport
        )

    def _endpoint(self, path: str) -> str:
        clean_path = path if path.startswith("/") else f"/{path}"
        return f"{self.base_url}{FLEET_API_PREFIX}{clean_path}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        sensitive_response: bool = False,
    ) -> tuple[int, bytes]:
        url = self._endpoint(path)
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "silvasonic-provision",
        }
        if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            headers[CSRF_HEADER_NAME] = CSRF_HEADER_VALUE

        body_bytes: bytes | None = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            body_bytes = json.dumps(dict(json_body), ensure_ascii=False).encode("utf-8")

        try:
            status, _resp_headers, resp_body = self._transport(
                method.upper(), url, headers, body_bytes, self.timeout_s
            )
        except (ssl.SSLError, OSError, http.client.HTTPException, TimeoutError) as exc:
            raise _transport_error(exc) from exc
        # Never follow redirects; never log response headers or bodies.
        if 300 <= status < 400:
            raise FleetRedirectError(
                f"fleet administration listener returned unexpected redirect HTTP {status} "
                f"for {method.upper()} {path}; redirects are never followed"
            )
        if sensitive_response and status >= 400:
            # Do not echo body or headers from a sensitive endpoint beyond sanitized status.
            code, reason = _extract_problem_reason(resp_body, status=status, redactor=self.redactor)
            if status == 409:
                raise FleetConflictError(status, reason, code=code)
            if status in {502, 503, 504}:
                raise FleetUnavailableError(
                    f"fleet token request failed without a clear answer (HTTP {status}: {reason})",
                    reason_kind="gateway_error",
                )
            raise FleetError(f"fleet token request failed with HTTP {status}: {reason}")
        return status, resp_body

    def register_station(
        self,
        station_id: str,
        *,
        name: str,
        group: str,
    ) -> dict[str, Any]:
        """Register or idempotently verify an expected station via ``PUT /stations/{id}``."""
        uuid.UUID(station_id)
        status, resp_body = self._request(
            "PUT",
            f"/stations/{station_id}",
            json_body={"name": name, "group": group},
        )
        if status in {200, 201}:
            try:
                doc = json.loads(resp_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise FleetError(
                    f"fleet server returned invalid JSON for station registration (HTTP {status})"
                ) from exc
            if not isinstance(doc, dict) or doc.get("id") != station_id:
                raise FleetError("fleet server returned unexpected station registration document")
            return doc

        if status in {404, 405}:
            raise FleetUnavailableError(
                f"no station registration on this server (HTTP {status})",
                reason_kind="unsupported",
            )

        code, reason = _extract_problem_reason(resp_body, status=status, redactor=self.redactor)
        if status == 409:
            raise FleetConflictError(
                409,
                f"fleet server refused station registration (409 {code or 'conflict'}): {reason}",
                code=code,
            )
        raise FleetError(
            f"fleet station registration failed (HTTP {status} {code or ''}): {reason}".strip()
        )

    def get_station(self, station_id: str) -> dict[str, Any] | None:
        """Fetch one station via ``GET /stations/{station_id}`` (``None`` on 404)."""
        uuid.UUID(station_id)
        status, resp_body = self._request("GET", f"/stations/{station_id}")
        if status == 404:
            return None
        if status in {401, 403}:
            code, reason = _extract_problem_reason(resp_body, status=status, redactor=self.redactor)
            raise FleetAuthError(
                status,
                f"fleet server refused login (HTTP {status} {code or ''}): {reason}".strip(),
                code=code,
            )
        if status != 200:
            code, reason = _extract_problem_reason(resp_body, status=status, redactor=self.redactor)
            raise FleetError(
                f"fleet station lookup failed (HTTP {status} {code or ''}): {reason}".strip()
            )
        try:
            doc = json.loads(resp_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FleetError("fleet server returned invalid JSON for station lookup") from exc
        if not isinstance(doc, dict) or doc.get("id") != station_id:
            raise FleetError("fleet server returned unexpected station lookup document")
        return doc

    def list_stations(self, *, lifecycles: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """List stations via paginated ``GET /stations`` (optionally filtered by *lifecycles*)."""
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        lifecycle_param = ",".join(lifecycles) if lifecycles else None
        for _ in range(1000):
            params: list[tuple[str, str]] = []
            if lifecycle_param:
                params.append(("lifecycle", lifecycle_param))
            if cursor is not None:
                params.append(("cursor", cursor))
            query = urllib.parse.urlencode(params)
            path = f"/stations?{query}" if query else "/stations"
            status, resp_body = self._request("GET", path)
            if status in {401, 403}:
                code, reason = _extract_problem_reason(
                    resp_body, status=status, redactor=self.redactor
                )
                raise FleetAuthError(
                    status,
                    f"fleet server refused login (HTTP {status} {code or ''}): {reason}".strip(),
                    code=code,
                )
            if status in {404, 405}:
                raise FleetUnavailableError(
                    f"fleet administration stations API not available at this URL "
                    f"(HTTP {status}); check SILVASONIC_FLEET_ADMIN_URL",
                    reason_kind="unsupported",
                )
            if status != 200:
                code, reason = _extract_problem_reason(
                    resp_body, status=status, redactor=self.redactor
                )
                raise FleetError(
                    f"fleet station listing failed (HTTP {status} {code or ''}): {reason}".strip()
                )
            try:
                doc = json.loads(resp_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise FleetError("fleet server returned invalid JSON for station listing") from exc
            if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
                raise FleetError("fleet server returned malformed station listing response")
            for item in doc["items"]:
                if isinstance(item, dict):
                    items.append(item)
            next_cursor = doc.get("next_cursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return items

    def verify_admin_stations_api(self) -> None:
        """Confirm that ``GET /stations`` on the administration API answers HTTP 200 (F1)."""
        status, resp_body = self._request("GET", "/stations?limit=1")
        if status in {401, 403}:
            code, reason = _extract_problem_reason(resp_body, status=status, redactor=self.redactor)
            raise FleetAuthError(
                status,
                f"fleet server refused login (HTTP {status} {code or ''}): {reason}".strip(),
                code=code,
            )
        if status in {404, 405}:
            raise FleetUnavailableError(
                f"fleet administration stations API not available at this URL "
                f"(HTTP {status}); check SILVASONIC_FLEET_ADMIN_URL",
                reason_kind="unsupported",
            )
        if status != 200:
            code, reason = _extract_problem_reason(resp_body, status=status, redactor=self.redactor)
            raise FleetError(
                f"fleet administration stations check failed (HTTP {status} {code or ''}): "
                f"{reason}".strip()
            )
        try:
            doc = json.loads(resp_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FleetError("fleet server returned invalid JSON for stations API check") from exc
        if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
            raise FleetError("fleet server returned malformed response for stations API check")

    def list_active_alerts(self) -> list[dict[str, Any]]:
        """List all active fleet alerts via paginated ``GET /alerts?state=active``."""
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(1000):
            params: list[tuple[str, str]] = [("state", "active")]
            if cursor is not None:
                params.append(("cursor", cursor))
            path = f"/alerts?{urllib.parse.urlencode(params)}"
            status, resp_body = self._request("GET", path)
            if status in {401, 403}:
                code, reason = _extract_problem_reason(
                    resp_body, status=status, redactor=self.redactor
                )
                raise FleetAuthError(
                    status,
                    f"fleet server refused login (HTTP {status} {code or ''}): {reason}".strip(),
                    code=code,
                )
            if status != 200:
                code, reason = _extract_problem_reason(
                    resp_body, status=status, redactor=self.redactor
                )
                raise FleetError(
                    f"fleet alert listing failed (HTTP {status} {code or ''}): {reason}".strip()
                )
            try:
                doc = json.loads(resp_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise FleetError("fleet server returned invalid JSON for alert listing") from exc
            if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
                raise FleetError("fleet server returned malformed alert listing response")
            for item in doc["items"]:
                if isinstance(item, dict):
                    items.append(item)
            next_cursor = doc.get("next_cursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return items

    def update_station_lifecycle(
        self,
        station_id: str,
        *,
        lifecycle: Literal["delivered", "retired"],
    ) -> dict[str, Any]:
        """Set a station's lifecycle via ``PATCH /stations/{station_id}`` (ADR-0057 §2.7)."""
        uuid.UUID(station_id)
        status, resp_body = self._request(
            "PATCH",
            f"/stations/{station_id}",
            json_body={"lifecycle": lifecycle},
        )
        if status == 200:
            try:
                doc = json.loads(resp_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise FleetError(
                    "fleet server returned invalid JSON for station lifecycle update"
                ) from exc
            if not isinstance(doc, dict) or doc.get("id") != station_id:
                raise FleetError("fleet server returned unexpected station lifecycle document")
            return doc
        if status == 404:
            raise FleetNotFoundError(f"station {station_id} not found on fleet server (HTTP 404)")
        code, reason = _extract_problem_reason(resp_body, status=status, redactor=self.redactor)
        if status in {401, 403}:
            raise FleetAuthError(
                status,
                f"fleet server refused login (HTTP {status} {code or ''}): {reason}".strip(),
                code=code,
            )
        if status == 409:
            raise FleetConflictError(
                409,
                f"fleet server refused lifecycle '{lifecycle}' (409 {code or 'conflict'}): "
                f"{reason}",
                code=code,
            )
        raise FleetError(
            f"fleet station lifecycle update failed (HTTP {status} {code or ''}): {reason}".strip()
        )

    def ensure_station_registered_for_existing(
        self,
        station_id: str,
        *,
        name: str,
        group: str,
    ) -> dict[str, Any]:
        """Register or verify an existing station (accepting ``409 station_already_reported``).

        Distinguishes a station that has already reported (no conflict for ``enrol``/``replace``)
        from a retired station (``station_retired``) or a name belonging to another station
        (``station_name_taken``) (R14).
        """
        try:
            return self.register_station(station_id, name=name, group=group)
        except FleetConflictError as exc:
            if exc.code == "station_already_reported":
                existing = self.get_station(station_id)
                if existing is None:
                    raise FleetError(
                        f"station {station_id} answered station_already_reported but "
                        "GET /stations/{station_id} returned 404"
                    ) from exc
                if existing.get("lifecycle") == "retired":
                    raise FleetConflictError(
                        409,
                        f"fleet server refused station {station_id}: station is retired",
                        code="station_retired",
                    ) from exc
                return existing
            raise

    def create_bound_token(self, *, name: str, station_id: str) -> MintedToken:
        """Mint one token bound to *station_id* via ``POST /station-tokens``."""
        uuid.UUID(station_id)
        status, resp_body = self._request(
            "POST",
            "/station-tokens",
            json_body={"name": name, "station_id": station_id},
            sensitive_response=True,
        )
        if status != 201:
            raise FleetError(f"unexpected HTTP {status} when creating bound station token")

        try:
            doc = json.loads(resp_body.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise FleetUnavailableError(
                "fleet server returned unreadable body for minted token (HTTP 201)",
                reason_kind="unreadable_response",
            ) from exc

        if not isinstance(doc, dict):
            raise FleetUnavailableError(
                "fleet server returned non-object response for minted token (HTTP 201)",
                reason_kind="unreadable_response",
            )

        # Register the token secret immediately before any further validation so it can never leak.
        raw_secret = doc.get("token")
        if isinstance(raw_secret, str) and raw_secret:
            self.redactor.register(raw_secret)

        raw_id = doc.get("id")
        raw_prefix = doc.get("token_prefix")
        raw_station = doc.get("station_id")
        if raw_station is not None and raw_station != station_id:
            # A token was minted, for whichever station: a lost answer, not a refusal.
            raise FleetUnavailableError(
                "fleet server returned mismatched station_id for bound station token",
                reason_kind="unreadable_response",
            )
        if (
            not isinstance(raw_id, str)
            or not isinstance(raw_prefix, str)
            or not isinstance(raw_secret, str)
            or not raw_secret.startswith("sft_")
            or raw_station != station_id
        ):
            raise FleetUnavailableError(
                "fleet server returned incomplete bound station token (HTTP 201)",
                reason_kind="unreadable_response",
            )
        try:
            uuid.UUID(raw_id)
        except ValueError as exc:
            raise FleetUnavailableError(
                "fleet server returned invalid token identifier UUID (HTTP 201)",
                reason_kind="unreadable_response",
            ) from exc

        return MintedToken(
            token_id=raw_id,
            token_prefix=raw_prefix,
            station_id=station_id,
            token_secret=raw_secret,
        )

    def list_tokens_for_station(self, station_id: str) -> list[str]:
        """Return every token UUID currently bound to *station_id* on the server (L4)."""
        uuid.UUID(station_id)
        found: list[str] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(1000):
            path = "/station-tokens"
            if cursor is not None:
                path = f"{path}?cursor={urllib.parse.quote(cursor, safe='')}"
            status, resp_body = self._request("GET", path)
            if status != 200:
                code, reason = _extract_problem_reason(
                    resp_body, status=status, redactor=self.redactor
                )
                raise FleetError(
                    f"fleet token listing failed (HTTP {status} {code or ''}): {reason}".strip()
                )
            try:
                doc = json.loads(resp_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise FleetError("fleet server returned invalid JSON for token listing") from exc
            if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
                raise FleetError("fleet server returned malformed token listing response")
            for item in doc["items"]:
                if (
                    isinstance(item, dict)
                    and item.get("station_id") == station_id
                    and isinstance(item.get("id"), str)
                ):
                    found.append(item["id"])
            next_cursor = doc.get("next_cursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return found

    def revoke_token(self, token_id: str) -> bool:
        """Revoke *token_id* via ``DELETE /station-tokens/{id}`` (True if deleted, False if 404)."""
        uuid.UUID(token_id)
        status, resp_body = self._request("DELETE", f"/station-tokens/{token_id}")
        if status == 204:
            return True
        if status == 404:
            return False
        code, reason = _extract_problem_reason(resp_body, status=status, redactor=self.redactor)
        raise FleetError(
            f"fleet token revocation failed (HTTP {status} {code or ''}): {reason}".strip()
        )
