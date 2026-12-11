"""HTTP security middleware, trusted-proxy helpers, scheme-aware cookies & CSRF (ADR-0034).

Provides:
*   :class:`AuthHttpMiddleware`: enforces the ``/api/v1`` request body-size limit
    (64 KiB by default, with an explicit per-operation override table) before any
    route dependency runs for both declared ``Content-Length`` and chunked
    streaming bodies, and sets ``Cache-Control: no-store`` + ``Pragma: no-cache``
    on every response (2xx, 4xx, 5xx) for ``/api/v1/setup`` and ``/api/v1/auth/*``.
*   Trusted-proxy resolution for client IP (rightmost untrusted ``X-Forwarded-For``
    hop), HTTPS transport scheme (``X-Forwarded-Proto``), and effective host
    (``X-Forwarded-Host``), ignoring all forwarded headers unless the direct TCP
    peer belongs to ``SILVASONIC_API_TRUSTED_PROXIES``.
*   ADR-0034 §5.3 scheme-aware cookie helpers (``__Host-Http-silvasonic_session``
    on HTTPS vs ``silvasonic_session`` on plain HTTP, never letting the plain
    cookie shadow ``__Host-Http-`` on HTTPS; matching ``Secure`` rule on
    ``silvasonic_device``).
*   :func:`verify_csrf`: enforces ``X-Silvasonic-Csrf: 1``, ``Sec-Fetch-Site``,
    and ``Origin``/``Host`` agreement on unsafe methods without a Bearer token.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

from fastapi import Request, Response
from silvasonic.api.auth.policy import SAFE_METHODS, UNSAFE_METHODS
from silvasonic.api.auth.sessions import SESSION_ABSOLUTE_TTL
from silvasonic.api.contract import path_pattern
from silvasonic.api.deps import API_PREFIX
from silvasonic.apikit.problems import ApiError, problem_response
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

type IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

#: Default maximum request body size under ``/api/v1`` in bytes (64 KiB, M-5).
DEFAULT_BODY_MAX_BYTES = 65_536

#: Operations under ``/api/v1`` that need a request body cap above 64 KiB (M-5).
#: Keys are ``(METHOD, OpenAPI path template without /api/v1)``.  Every entry is
#: verified against ``docs/api/openapi.yaml`` by unit tests (must exist and
#: declare ``requestBody``).  Today no Station API operation takes a binary or
#: large body, so the table is empty.
BODY_LIMIT_OVERRIDES: Mapping[tuple[str, str], int] = {}

#: Session cookie name on HTTPS requests (ADR-0034 §2 / §5.3).
HTTPS_SESSION_COOKIE_NAME = "__Host-Http-silvasonic_session"

#: Session cookie name on plain HTTP requests (ADR-0034 §5.3).
HTTP_SESSION_COOKIE_NAME = "silvasonic_session"

#: Long-lived trusted-device cookie name (ADR-0034 §2).
DEVICE_COOKIE_NAME = "silvasonic_device"

#: Max-Age (seconds) of ``silvasonic_device`` (365 days).
DEVICE_COOKIE_MAX_AGE_S = 31_536_000

#: Default Max-Age (seconds) of the session cookie (30 days absolute TTL).
_DEFAULT_SESSION_COOKIE_MAX_AGE_S = int(SESSION_ABSOLUTE_TTL.total_seconds())

#: Custom header required on unsafe non-Bearer requests (ADR-0034 §2, L-5).
CSRF_HEADER = "X-Silvasonic-Csrf"

#: Required value of :data:`CSRF_HEADER`.
CSRF_HEADER_VALUE = "1"

#: ``Sec-Fetch-Site`` values permitted for same-origin browser requests.
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})

#: Prefix paths whose responses always carry ``Cache-Control: no-store`` and ``Pragma: no-cache``.
_SETUP_PREFIX = f"{API_PREFIX}/setup"
_AUTH_PREFIX = f"{API_PREFIX}/auth"


class _PayloadTooLargeError(Exception):
    """Internal control-flow signal when a streaming request exceeds its byte cap."""


def is_auth_no_store_path(path: str) -> bool:
    """Return ``True`` iff *path* is ``/api/v1/setup`` or under ``/api/v1/auth/*``."""
    return (
        path in (_SETUP_PREFIX, _AUTH_PREFIX)
        or path.startswith(f"{_SETUP_PREFIX}/")
        or path.startswith(f"{_AUTH_PREFIX}/")
    )


def _is_api_path(path: str) -> bool:
    """Return ``True`` iff *path* falls under ``/api/v1``."""
    return path == API_PREFIX or path.startswith(f"{API_PREFIX}/")


def _compile_overrides(
    overrides: Mapping[tuple[str, str], int],
) -> tuple[tuple[str, re.Pattern[str], int], ...]:
    return tuple(
        (method.upper(), path_pattern(API_PREFIX, template), cap)
        for (method, template), cap in overrides.items()
    )


def body_limit_for(
    method: str,
    path: str,
    *,
    default_max_bytes: int = DEFAULT_BODY_MAX_BYTES,
    overrides: Mapping[tuple[str, str], int] = BODY_LIMIT_OVERRIDES,
) -> int:
    """Return the maximum body size in bytes allowed for ``(method, path)``."""
    verb = method.upper()
    for override_method, pattern, cap in _compile_overrides(overrides):
        if verb == override_method and pattern.fullmatch(path):
            return cap
    return default_max_bytes


def _parse_ip_address(raw: str | None) -> IpAddress | None:
    """Parse an IPv4 or IPv6 address (with optional port/brackets), unwrapping IPv4-mapped IPv6."""
    if not raw:
        return None
    token = raw.strip()
    if not token:
        return None
    if token.startswith("["):
        closing = token.find("]")
        if closing == -1:
            return None
        host = token[1:closing]
        rest = token[closing + 1 :]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return None
        token = host
    elif token.count(":") == 1:
        host, port = token.rsplit(":", 1)
        if port.isdigit():
            token = host
    try:
        parsed = ipaddress.ip_address(token)
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


def _ip_in_networks(address: IpAddress, networks: Sequence[IpNetwork]) -> bool:
    return any(address.version == network.version and address in network for network in networks)


def _trusted_networks_from_request(request: Request) -> tuple[IpNetwork, ...]:
    app = request.scope.get("app")
    state = getattr(app, "state", None)
    settings = getattr(state, "settings", None)
    networks = getattr(settings, "trusted_proxy_networks", ())
    return tuple(networks)


def is_trusted_proxy(request: Request) -> bool:
    """Return ``True`` iff *request*'s direct TCP peer belongs to ``API_TRUSTED_PROXIES``."""
    networks = _trusted_networks_from_request(request)
    if not networks or request.client is None:
        return False
    peer = _parse_ip_address(request.client.host)
    if peer is None:
        return False
    return _ip_in_networks(peer, networks)


def _split_header_values(request: Request, name: str) -> list[str]:
    values: list[str] = []
    for raw in request.headers.getlist(name):
        for part in raw.split(","):
            item = part.strip()
            if item:
                values.append(item)
    return values


def client_ip_from_request(request: Request) -> str | None:
    """Resolve the client IP, honoring ``X-Forwarded-For`` only behind a trusted proxy.

    When the direct TCP peer belongs to ``SILVASONIC_API_TRUSTED_PROXIES``,
    walks ``X-Forwarded-For`` from rightmost to leftmost and returns the first
    untrusted hop (or the leftmost valid hop if every hop is trusted).  When the
    direct peer is untrusted or ``X-Forwarded-For`` is absent/malformed, returns
    the direct TCP peer address and ignores forwarded headers completely.
    """
    raw_peer = request.client.host if request.client is not None else None
    peer_ip = _parse_ip_address(raw_peer)
    direct = str(peer_ip) if peer_ip is not None else (raw_peer or None)

    networks = _trusted_networks_from_request(request)
    if not networks or peer_ip is None or not _ip_in_networks(peer_ip, networks):
        return direct

    hops = _split_header_values(request, "x-forwarded-for")
    if not hops:
        return direct

    last_valid: IpAddress | None = None
    for hop in reversed(hops):
        hop_ip = _parse_ip_address(hop)
        if hop_ip is None:
            return direct
        last_valid = hop_ip
        if not _ip_in_networks(hop_ip, networks):
            return str(hop_ip)
    return str(last_valid) if last_valid is not None else direct


def is_https_request(request: Request) -> bool:
    """Return whether *request* arrived over HTTPS per the trusted-proxy rule (ADR-0034 §5.3).

    Ignores ``X-Forwarded-Proto`` completely unless the direct TCP peer belongs
    to ``SILVASONIC_API_TRUSTED_PROXIES``.  When trusted, uses the rightmost
    ``X-Forwarded-Proto`` token so a client-prepended header cannot override the
    proxy's own scheme.
    """
    direct_https = request.url.scheme.lower() == "https"
    if not is_trusted_proxy(request):
        return direct_https
    protos = [p.lower() for p in _split_header_values(request, "x-forwarded-proto")]
    if protos:
        rightmost = protos[-1]
        if rightmost == "https":
            return True
        if rightmost == "http":
            return False
    return direct_https


def effective_host_from_request(request: Request) -> str | None:
    """Return the effective ``Host`` (using ``X-Forwarded-Host`` only from a trusted proxy)."""
    if is_trusted_proxy(request):
        forwarded_hosts = _split_header_values(request, "x-forwarded-host")
        if forwarded_hosts:
            return forwarded_hosts[-1]
    return request.headers.get("host")


def session_cookie_name(is_https: bool) -> str:
    """Return the ADR-0034 §5.3 session cookie name for *is_https*."""
    return HTTPS_SESSION_COOKIE_NAME if is_https else HTTP_SESSION_COOKIE_NAME


def set_session_cookie(
    response: Response,
    raw_token: str,
    *,
    is_https: bool,
    max_age: int | None = _DEFAULT_SESSION_COOKIE_MAX_AGE_S,
) -> None:
    """Set the scheme-appropriate ``HttpOnly; SameSite=Strict; Path=/`` session cookie."""
    response.set_cookie(
        key=session_cookie_name(is_https),
        value=raw_token,
        max_age=max_age,
        path="/",
        domain=None,
        secure=is_https,
        httponly=True,
        samesite="strict",
    )


def clear_session_cookie(response: Response, *, is_https: bool) -> None:
    """Expire the scheme-appropriate session cookie."""
    response.delete_cookie(
        key=session_cookie_name(is_https),
        path="/",
        domain=None,
        secure=is_https,
        httponly=True,
        samesite="strict",
    )


def read_session_cookie(request: Request) -> str | None:
    """Read the session cookie matching the request's scheme.

    On HTTPS, reads only ``__Host-Http-silvasonic_session`` so a plain-HTTP
    ``silvasonic_session`` cookie can never shadow or fixate an HTTPS session.
    """
    value = request.cookies.get(session_cookie_name(is_https_request(request)))
    return value or None


def set_device_cookie(
    response: Response,
    device_id: str,
    *,
    is_https: bool,
    max_age: int = DEVICE_COOKIE_MAX_AGE_S,
) -> None:
    """Set the 1-year ``silvasonic_device`` cookie with scheme-matched ``Secure`` attribute."""
    response.set_cookie(
        key=DEVICE_COOKIE_NAME,
        value=device_id,
        max_age=max_age,
        path="/",
        domain=None,
        secure=is_https,
        httponly=True,
        samesite="strict",
    )


def clear_device_cookie(response: Response, *, is_https: bool) -> None:
    """Expire the ``silvasonic_device`` cookie."""
    response.delete_cookie(
        key=DEVICE_COOKIE_NAME,
        path="/",
        domain=None,
        secure=is_https,
        httponly=True,
        samesite="strict",
    )


def read_device_cookie(request: Request) -> str | None:
    """Read the ``silvasonic_device`` cookie value, or ``None`` if absent/empty."""
    value = request.cookies.get(DEVICE_COOKIE_NAME)
    return value or None


def extract_bearer_token(request: Request) -> str | None:
    """Return the non-empty Bearer token from ``Authorization``, ignoring other schemes."""
    header = request.headers.get("authorization")
    if header is None:
        return None
    scheme, _, param = header.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = param.strip()
    return token or None


def _normalize_hostname(hostname: str | None) -> str | None:
    if not hostname:
        return None
    lowered = hostname.lower()
    if ":" in lowered:
        try:
            return ipaddress.IPv6Address(lowered).compressed
        except ValueError:
            return None
    return lowered


def _origin_matches_request(origin: str, request: Request) -> bool:
    raw = origin.strip()
    if not raw or raw.lower() == "null":
        return False
    try:
        parsed = urlsplit(raw)
        origin_port = parsed.port
    except ValueError:
        return False
    origin_scheme = parsed.scheme.lower()
    if origin_scheme not in {"http", "https"}:
        return False
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return False
    expected_scheme = "https" if is_https_request(request) else "http"
    if origin_scheme != expected_scheme:
        return False
    origin_host = _normalize_hostname(parsed.hostname)
    if origin_host is None:
        return False

    effective_host = effective_host_from_request(request)
    if not effective_host or not effective_host.strip():
        return False
    try:
        host_parsed = urlsplit(f"{expected_scheme}://{effective_host.strip()}")
        host_port = host_parsed.port
    except ValueError:
        return False
    if (
        host_parsed.username is not None
        or host_parsed.password is not None
        or host_parsed.path
        or host_parsed.query
        or host_parsed.fragment
    ):
        return False
    host_name = _normalize_hostname(host_parsed.hostname)
    if host_name is None:
        return False

    default_port = 443 if expected_scheme == "https" else 80
    norm_origin_port = origin_port if origin_port is not None else default_port
    norm_host_port = host_port if host_port is not None else default_port
    return (origin_host, norm_origin_port) == (host_name, norm_host_port)


def verify_csrf(request: Request) -> None:
    """Enforce CSRF defence on unsafe requests that carry no Bearer token (ADR-0034, L-5).

    *   Safe methods (``GET``, ``HEAD``, ``OPTIONS``) pass.
    *   Requests with ``Authorization: Bearer <token>`` carry no ambient
        credentials and bypass CSRF.
    *   Every other unsafe request (``POST``, ``PUT``, ``PATCH``, ``DELETE``) —
        whether or not it carries a session cookie — must send
        ``X-Silvasonic-Csrf: 1``, have ``Sec-Fetch-Site`` in
        ``{"same-origin", "none"}`` when present, and have an ``Origin``
        matching the station's effective scheme, host and port when present;
        otherwise raises ``ApiError(403, "csrf_rejected", ...)``.
    """
    if request.method.upper() not in UNSAFE_METHODS:
        return
    if extract_bearer_token(request) is not None:
        return
    if request.headers.get(CSRF_HEADER) != CSRF_HEADER_VALUE:
        raise ApiError(
            403,
            "csrf_rejected",
            f"Unsafe requests without a Bearer token require {CSRF_HEADER}: {CSRF_HEADER_VALUE}.",
        )
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site.strip().lower() not in _ALLOWED_FETCH_SITES:
        raise ApiError(
            403,
            "csrf_rejected",
            "Cross-site request rejected.",
        )
    origin = request.headers.get("origin")
    if origin is not None and not _origin_matches_request(origin, request):
        raise ApiError(
            403,
            "csrf_rejected",
            "Request origin does not match this station.",
        )


def _content_length_exceeds(headers: Headers, limit: int) -> bool:
    for raw in headers.getlist("content-length"):
        stripped = raw.strip()
        if stripped.isdigit() and int(stripped) > limit:
            return True
    return False


def _has_nonzero_content_length(headers: Headers) -> bool:
    return any(raw.strip() not in ("", "0") for raw in headers.getlist("content-length"))


class AuthHttpMiddleware:
    """ASGI middleware enforcing ``/api/v1`` body limits and auth ``no-store`` headers.

    Must be registered **before** :class:`RequestIdMiddleware` (Starlette LIFO)
    so ``RequestIdMiddleware`` runs outermost and ``413 payload_too_large``
    responses carry ``X-Request-Id`` in both headers and the problem document.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        default_body_max_bytes: int = DEFAULT_BODY_MAX_BYTES,
        body_limit_overrides: Mapping[tuple[str, str], int] = BODY_LIMIT_OVERRIDES,
    ) -> None:
        """Wrap *app* with the given default byte cap and per-operation override table."""
        self.app = app
        self.default_body_max_bytes = default_body_max_bytes
        self._compiled_overrides = _compile_overrides(body_limit_overrides)

    def _limit_for(self, method: str, path: str) -> int:
        verb = method.upper()
        for override_method, pattern, cap in self._compiled_overrides:
            if verb == override_method and pattern.fullmatch(path):
                return cap
        return self.default_body_max_bytes

    async def _send_payload_too_large(
        self, scope: Scope, receive: Receive, send: Send, limit: int
    ) -> None:
        problem = ApiError(
            413,
            "payload_too_large",
            f"Request body exceeds the maximum allowed size of {limit} bytes.",
            headers={"Connection": "close"},
        )
        await problem_response(Request(scope), problem)(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Apply trusted-proxy scheme, ``/api/v1`` body caps, and auth ``no-store`` headers."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        if is_trusted_proxy(request):
            effective_scheme = "https" if is_https_request(request) else "http"
            if scope.get("scheme") != effective_scheme:
                scope = dict(scope)
                scope["scheme"] = effective_scheme

        path = str(scope.get("path", ""))
        under_api = _is_api_path(path)
        no_store = is_auth_no_store_path(path)
        if not under_api and not no_store:
            await self.app(scope, receive, send)
            return

        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                if no_store:
                    headers = MutableHeaders(scope=message)
                    headers["Cache-Control"] = "no-store"
                    headers["Pragma"] = "no-cache"
            await send(message)

        next_receive: Receive = receive
        limit = self.default_body_max_bytes
        if under_api:
            method = str(scope.get("method", "GET")).upper()
            limit = self._limit_for(method, path)
            headers = Headers(scope=scope)
            if _content_length_exceeds(headers, limit):
                await self._send_payload_too_large(scope, receive, send_wrapper, limit)
                return

            has_transfer_encoding = "transfer-encoding" in headers
            should_preread = (
                method not in SAFE_METHODS
                or has_transfer_encoding
                or _has_nonzero_content_length(headers)
            )
            if should_preread:
                buffered = bytearray()
                disconnected = False
                while True:
                    message = await receive()
                    msg_type = message["type"]
                    if msg_type == "http.disconnect":
                        disconnected = True
                        break
                    if msg_type != "http.request":
                        continue
                    chunk = message.get("body", b"")
                    if len(buffered) + len(chunk) > limit:
                        await self._send_payload_too_large(scope, receive, send_wrapper, limit)
                        return
                    buffered.extend(chunk)
                    if not message.get("more_body", False):
                        break

                body_bytes = bytes(buffered)
                replay_messages: list[Message] = []
                if disconnected:
                    if body_bytes:
                        replay_messages.append(
                            {"type": "http.request", "body": body_bytes, "more_body": True}
                        )
                    replay_messages.append({"type": "http.disconnect"})
                else:
                    replay_messages.append(
                        {"type": "http.request", "body": body_bytes, "more_body": False}
                    )
                replay_index = 0

                async def replay_receive() -> Message:
                    nonlocal replay_index
                    if replay_index < len(replay_messages):
                        next_message = replay_messages[replay_index]
                        replay_index += 1
                        return next_message
                    if disconnected:
                        return {"type": "http.disconnect"}
                    return await receive()

                next_receive = replay_receive
            else:
                seen_bytes = 0

                async def guarded_receive() -> Message:
                    nonlocal seen_bytes
                    message = await receive()
                    if message["type"] == "http.request":
                        chunk = message.get("body", b"")
                        seen_bytes += len(chunk)
                        if seen_bytes > limit:
                            raise _PayloadTooLargeError
                    return message

                next_receive = guarded_receive

        try:
            await self.app(scope, next_receive, send_wrapper)
        except _PayloadTooLargeError:
            if not response_started:
                await self._send_payload_too_large(scope, receive, send_wrapper, limit)
        except Exception:
            if no_store and not response_started:
                await problem_response(
                    Request(scope),
                    ApiError(500, "internal_error"),
                )(scope, receive, send_wrapper)
            raise
