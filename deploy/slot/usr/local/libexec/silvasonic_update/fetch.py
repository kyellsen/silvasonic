"""Unprivileged network Fetch half of ``silvasonic-update`` (D1, R1, R3, R4, R5).

Runs under dedicated user ``silvasonic-update-fetch`` with network access and
writes ONLY inside its own spool directory (``/data/update-spool``). Uses the
shared :func:`silvasonic_update.judge.judge_channel` function before downloading
any bundle or missing model.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import http.client
import json
import os
import re
import secrets
import shutil
import ssl
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from silvasonic_slot.bundle import (
    BundleVerificationError,
    hash_file_sha256,
    parse_rfc3339_utc,
    verify_and_read_bundle,
)
from silvasonic_slot.state import utc_now_iso
from silvasonic_slot.switcher import _default_is_clock_synced, _default_running_slot_metadata

from .config import (
    DEFAULT_STATION_ID_PATH,
    DEFAULT_UPDATE_ENV_PATH,
    is_loopback_host,
    load_update_config,
    validate_update_url,
)
from .judge import (
    MAX_CHANNEL_ENVELOPE_BYTES,
    JudgeResult,
    StatusPhase,
    judge_channel,
)
from .state import (
    compute_backoff_seconds,
    read_fetch_hint,
    sequence_key,
    write_json_atomic,
)

#: HTTP request timeout for channel check and download reads (seconds, R1).
HTTP_TIMEOUT_S = 30.0

#: Maximum redirect hops allowed per request.
MAX_REDIRECTS = 5

#: Minimum absolute free space on ``data`` after download (3 GiB, R4).
MIN_FREE_BYTES_AFTER_DOWNLOAD = 3 * 1024 * 1024 * 1024

#: Minimum fraction of total ``data`` space free after download (5 %, R4).
MIN_FREE_FRACTION_AFTER_DOWNLOAD = 0.05

#: Safety upper cap when a model entry omits ``size_bytes`` (4 GiB).
DEFAULT_MAX_MODEL_BYTES = 4 * 1024 * 1024 * 1024

#: Streaming chunk size (64 KiB) for smooth rate limiting and prompt stop checks.
_STREAM_CHUNK_BYTES = 64 * 1024

_UA_SAFE_RE = re.compile(r"[^A-Za-z0-9._+-]")
_CONTENT_RANGE_RE = re.compile(r"\Abytes\s+(\d+)-(\d+)/(\d+|\*)\Z", re.IGNORECASE)


def build_user_agent(running_release: str | None) -> str:
    """Return ``silvasonic-update/<release>`` with no station identifier (R1)."""
    cleaned = _UA_SAFE_RE.sub("", (running_release or "unknown").strip()) or "unknown"
    return f"silvasonic-update/{cleaned[:64]}"


def _parse_metered_output(raw: str) -> bool | None:
    """Parse ``nmcli`` or ``busctl`` metered output into True/False/None (R4)."""
    for line in raw.splitlines():
        val = line.strip().lower()
        if not val:
            continue
        if ":" in val:
            val = val.split(":", 1)[1].strip()
        if val in ("yes", "yes (guessed)", "guess-yes", "guess_yes", "1", "3", "u 1", "u 3"):
            return True
        if val in ("no", "no (guessed)", "guess-no", "guess_no", "2", "4", "u 2", "u 4"):
            return False
    return None


def default_is_metered() -> bool:
    """Return True if NetworkManager reports a metered or guessed-metered connection (R4)."""
    busctl = shutil.which("busctl")
    if busctl is not None:
        try:
            proc = subprocess.run(
                [
                    busctl,
                    "get-property",
                    "org.freedesktop.NetworkManager",
                    "/org/freedesktop/NetworkManager",
                    "org.freedesktop.NetworkManager",
                    "Metered",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=5.0,
            )
            if proc.returncode == 0:
                parsed = _parse_metered_output(proc.stdout)
                if parsed is not None:
                    return parsed
        except (OSError, subprocess.TimeoutExpired):
            pass

    nmcli = shutil.which("nmcli")
    if nmcli is not None:
        for cmd in (
            [nmcli, "-t", "-f", "METERED", "general"],
            [nmcli, "-t", "-f", "GENERAL.METERED", "device", "show"],
        ):
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5.0,
                )
                if proc.returncode == 0:
                    parsed = _parse_metered_output(proc.stdout)
                    if parsed is not None:
                        return parsed
            except (OSError, subprocess.TimeoutExpired):
                pass
    return False


def default_disk_usage(path: Path) -> tuple[int, int]:
    """Return ``(total_bytes, free_bytes)`` for ``path`` (or its existing ancestor)."""
    target = path
    while not target.exists() and target.parent != target:
        target = target.parent
    usage = shutil.disk_usage(target)
    return int(usage.total), int(usage.free)


def _default_running_release() -> str | None:
    rel, _built = _default_running_slot_metadata()
    return rel


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow redirects ONLY to HTTPS (or loopback HTTP when loopback HTTP initiated, R1)."""

    def __init__(self, *, allow_loopback_http: bool) -> None:
        super().__init__()
        self._allow_loopback_http = allow_loopback_http
        self._hops_by_req: weakref.WeakKeyDictionary[urllib.request.Request, int] = (
            weakref.WeakKeyDictionary()
        )

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        hops = self._hops_by_req.get(req, 0) + 1
        if hops > MAX_REDIRECTS:
            raise urllib.error.HTTPError(
                req.full_url, code, f"too many redirects (> {MAX_REDIRECTS})", headers, fp
            )
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        parts = urllib.parse.urlsplit(resolved)
        scheme = parts.scheme.lower()
        if parts.username is not None or parts.password is not None:
            raise urllib.error.URLError("refusing redirect containing credentials")
        allowed_http = (
            scheme == "http" and self._allow_loopback_http and is_loopback_host(parts.hostname)
        )
        if scheme != "https" and not allowed_http:
            raise urllib.error.URLError(
                f"refusing redirect to non-HTTPS URL scheme {scheme!r} ({parts.hostname!r})"
            )
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is not None:
            self._hops_by_req[new_req] = hops
            # Never carry Range/Host across an unexpected host change if urllib stripped/kept it.
            ua = req.get_header("User-agent")
            if ua:
                new_req.add_unredirected_header("User-Agent", ua)
        return new_req


def build_http_opener(
    *,
    allow_loopback_http: bool,
    ssl_context: ssl.SSLContext | None = None,
) -> urllib.request.OpenerDirector:
    """Build a proxy-free, system-CA-verified, HTTPS-redirect-enforcing opener (R1)."""
    ctx = ssl_context if ssl_context is not None else ssl.create_default_context()
    handlers: list[urllib.request.BaseHandler] = [
        urllib.request.ProxyHandler({}),
        _SafeRedirectHandler(allow_loopback_http=allow_loopback_http),
        urllib.request.HTTPSHandler(context=ctx),
    ]
    if allow_loopback_http:
        handlers.append(urllib.request.HTTPHandler())
    else:
        # Block plain HTTP completely when base URL is HTTPS.
        handlers.append(_RefuseHttpHandler())
    return urllib.request.build_opener(*handlers)


class _RefuseHttpHandler(urllib.request.BaseHandler):
    """Unconditionally refuse plain HTTP when HTTPS is required (R1)."""

    def http_open(self, req: urllib.request.Request) -> Any:
        raise urllib.error.URLError(f"plain HTTP refused for {req.full_url!r}")


@dataclass
class FetchEnvironment:
    """Injectable environment for :func:`run_fetch` (R1, R3, R4, R5)."""

    spool_dir: Path = Path("/data/update-spool")
    models_dir: Path = Path("/data/silvasonic/models")
    keyring_path: Path = Path("/usr/share/silvasonic/slot-keyring.pem")
    update_env_path: Path = DEFAULT_UPDATE_ENV_PATH
    station_id_path: Path = DEFAULT_STATION_ID_PATH
    platform: str = "rpi5-arm64"
    running_release: Callable[[], str | None] = _default_running_release
    now_utc: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC)
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    is_clock_synced: Callable[[], bool] = _default_is_clock_synced
    is_metered: Callable[[], bool] = default_is_metered
    disk_usage: Callable[[Path], tuple[int, int]] = default_disk_usage
    ssl_context: ssl.SSLContext | None = None
    opener: urllib.request.OpenerDirector | None = None
    http_timeout_s: float = HTTP_TIMEOUT_S


@dataclass
class FetchResult:
    """Structured result returned by :func:`run_fetch` (always exits 0 on expected no-update)."""

    phase: StatusPhase
    reason: str
    detail: str
    offered_release: str | None = None
    bundle_ready: bool = False
    models_ready: bool = False
    percent: int | None = None
    fetched_channel: bool = False
    bundle_sha256: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _read_fetch_state(spool_dir: Path) -> dict[str, Any]:
    p = spool_dir / "fetch-state.json"
    try:
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return {}
        doc = json.loads(p.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _write_fetch_state(spool_dir: Path, doc: dict[str, Any]) -> None:
    write_json_atomic(spool_dir / "fetch-state.json", doc, mode=0o644)


def _write_spool_bytes_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    dir_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    tmp_name = f".{target.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    replaced = False
    try:
        try:
            st = os.lstat(target.name, dir_fd=dir_fd)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise OSError(errno.ELOOP, f"refusing symlink in spool: {target}")
        except FileNotFoundError:
            pass
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
            dir_fd=dir_fd,
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        os.replace(tmp_name, target.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        os.close(dir_fd)


def _cleanup_spool_bundles(spool_dir: Path, *, keep_sha256: str | None) -> None:
    """Keep at most one bundle (and its ``.part``) in ``spool/bundles/`` (R4)."""
    bundles_dir = spool_dir / "bundles"
    if not bundles_dir.is_dir():
        return
    keep_names: set[str] = set()
    if keep_sha256:
        keep_names.add(f"{keep_sha256}.slot.tar")
        keep_names.add(f"{keep_sha256}.slot.tar.part")
    for entry in list(bundles_dir.iterdir()):
        if entry.name in keep_names:
            continue
        with contextlib.suppress(OSError):
            if entry.is_symlink() or entry.is_file():
                entry.unlink()


def _cleanup_spool_models(spool_dir: Path, *, keep_shas: set[str]) -> None:
    """Remove spooled model files not needed by the current offered bundle (R4, R5)."""
    models_dir = spool_dir / "models"
    if not models_dir.is_dir():
        return
    keep_names: set[str] = set()
    for sha in keep_shas:
        keep_names.add(sha)
        keep_names.add(f"{sha}.part")
    for entry in list(models_dir.iterdir()):
        if entry.name in keep_names:
            continue
        with contextlib.suppress(OSError):
            if entry.is_symlink() or entry.is_file():
                entry.unlink()


def _has_enough_space(
    disk_usage: Callable[[Path], tuple[int, int]],
    probe_path: Path,
    *,
    remaining_bytes: int,
) -> tuple[bool, str]:
    """Enforce R4: after download, at least 3 GiB AND 5 % of ``data`` remain free."""
    total_bytes, free_bytes = disk_usage(probe_path)
    free_after = free_bytes - max(0, remaining_bytes)
    min_pct = int(total_bytes * MIN_FREE_FRACTION_AFTER_DOWNLOAD)
    required = max(MIN_FREE_BYTES_AFTER_DOWNLOAD, min_pct)
    if free_after < required:
        return (
            False,
            f"free space after download ({free_after} B) < required {required} B "
            f"(3 GiB and 5 % of {total_bytes} B)",
        )
    return True, "ok"


def _fetch_channel_bytes(
    *,
    url: str,
    user_agent: str,
    opener: urllib.request.OpenerDirector,
    timeout_s: float,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[bytes | None, str | None, str]:
    """Fetch channel JSON envelope bounded to 64 KiB and total ``timeout_s`` deadline (R1, L3)."""
    deadline = monotonic() + timeout_s
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        },
        method="GET",
    )
    try:
        rem_open = deadline - monotonic()
        if rem_open <= 0:
            return None, "network_unreachable", "channel check exceeded total timeout"
        with opener.open(req, timeout=rem_open) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                return None, "fetch_failed", f"HTTP {status} fetching channel"
            chunks: list[bytes] = []
            total = 0
            while True:
                if monotonic() > deadline:
                    return (
                        None,
                        "network_unreachable",
                        f"channel check exceeded {timeout_s:.0f} s deadline",
                    )
                chunk = resp.read(16384)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_CHANNEL_ENVELOPE_BYTES:
                    return (
                        None,
                        "envelope_too_large",
                        f"channel response exceeded {MAX_CHANNEL_ENVELOPE_BYTES} bytes",
                    )
                chunks.append(chunk)
            return b"".join(chunks), None, "ok"
    except urllib.error.HTTPError as exc:
        return None, "fetch_failed", f"HTTP {exc.code} fetching channel"
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        return None, "network_unreachable", f"cannot reach update server: {exc}"


def _download_resumable_file(
    *,
    url: str,
    final_path: Path,
    expected_sha256: str,
    expected_size: int | None,
    max_size_bytes: int,
    space_limit_bytes: int | None = None,
    rate_limit_kib: int,
    user_agent: str,
    opener: urllib.request.OpenerDirector,
    timeout_s: float,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    stop_flag: threading.Event | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> tuple[bool, str, str, int | None]:
    """Download one file with HTTP Range resume, strict size cap, rate limit, and SHA-256 check."""
    final_path.parent.mkdir(parents=True, exist_ok=True)
    size_limit = expected_size if expected_size is not None else max_size_bytes

    # Already completed in spool? Verify regular non-symlink + exact size + SHA-256.
    if final_path.exists() or final_path.is_symlink():
        try:
            st = os.lstat(final_path)
            if (
                not stat.S_ISLNK(st.st_mode)
                and stat.S_ISREG(st.st_mode)
                and (expected_size is None or st.st_size == expected_size)
                and hash_file_sha256(final_path) == expected_sha256
            ):
                return True, "ok", "already verified in spool", 100
        except OSError:
            pass
        with contextlib.suppress(OSError):
            final_path.unlink()

    part_path = final_path.with_name(final_path.name + ".part")
    existing_offset = 0
    if part_path.exists() or part_path.is_symlink():
        try:
            st_part = os.lstat(part_path)
            if (
                stat.S_ISLNK(st_part.st_mode)
                or not stat.S_ISREG(st_part.st_mode)
                or st_part.st_size > size_limit
            ):
                part_path.unlink()
            elif st_part.st_size == expected_size and expected_size is not None:
                # Completed previously before rename; verify hash directly!
                if hash_file_sha256(part_path) == expected_sha256:
                    os.replace(part_path, final_path)
                    return True, "ok", "verified completed partial file", 100
                part_path.unlink()
            else:
                existing_offset = st_part.st_size
        except OSError:
            existing_offset = 0

    headers: dict[str, str] = {"User-Agent": user_agent}
    if existing_offset > 0:
        headers["Range"] = f"bytes={existing_offset}-"

    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        resp_ctx = opener.open(req, timeout=timeout_s)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and existing_offset > 0:
            # Server rejected our offset; discard .part and retry from 0 once.
            with contextlib.suppress(OSError):
                part_path.unlink()
            existing_offset = 0
            req2 = urllib.request.Request(url, headers={"User-Agent": user_agent}, method="GET")
            try:
                resp_ctx = opener.open(req2, timeout=timeout_s)
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                http.client.HTTPException,
            ) as exc2:
                return False, "network_unreachable", f"download failed: {exc2}", None
        else:
            return False, "fetch_failed", f"HTTP {exc.code} downloading {final_path.name}", None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        pct = int(existing_offset * 100 // size_limit) if size_limit > 0 else None
        return False, "network_unreachable", f"download unreachable: {exc}", pct

    bytes_per_sec = max(1, rate_limit_kib) * 1024
    session_start = monotonic()
    session_bytes = 0

    with resp_ctx as resp:
        status = getattr(resp, "status", 200)
        if status == 206 and existing_offset > 0:
            cr = resp.headers.get("Content-Range", "")
            m = _CONTENT_RANGE_RE.fullmatch(cr.strip())
            if m is None or int(m.group(1)) != existing_offset:
                # Server returned an unexpected range: restart cleanly from 0.
                return (
                    False,
                    "fetch_failed",
                    f"unexpected Content-Range {cr!r} for offset {existing_offset}",
                    None,
                )
            if expected_size is not None and m.group(3) != "*" and int(m.group(3)) != expected_size:
                with contextlib.suppress(OSError):
                    part_path.unlink()
                return (
                    False,
                    "download_size_exceeded",
                    f"server reported total size {m.group(3)} != signed {expected_size}",
                    None,
                )
            open_flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
            total_written = existing_offset
        elif status == 200:
            # Server sent full body from 0 (either fresh download or Range unsupported).
            cl_raw = resp.headers.get("Content-Length")
            if cl_raw is not None and cl_raw.strip().isdigit():
                cl_int = int(cl_raw.strip())
                if space_limit_bytes is not None and cl_int > space_limit_bytes:
                    with contextlib.suppress(OSError):
                        part_path.unlink()
                    return (
                        False,
                        "insufficient_space",
                        f"Content-Length {cl_int} exceeds free space budget {space_limit_bytes}",
                        None,
                    )
                if cl_int > size_limit:
                    with contextlib.suppress(OSError):
                        part_path.unlink()
                    return (
                        False,
                        "download_size_exceeded",
                        f"Content-Length {cl_int} exceeds signed size {size_limit}",
                        None,
                    )
            open_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
            total_written = 0
        else:
            return False, "fetch_failed", f"unexpected HTTP status {status}", None

        last_reported_pct = -5
        fd = os.open(part_path, open_flags, 0o644)
        try:
            with os.fdopen(fd, "wb") as out_fh:
                fd = -1
                if status == 206 and existing_offset > 0:
                    out_fh.seek(existing_offset)
                while True:
                    if stop_flag is not None and stop_flag.is_set():
                        out_fh.flush()
                        os.fsync(out_fh.fileno())
                        pct = int(total_written * 100 // size_limit) if size_limit > 0 else 0
                        return False, "download_incomplete", "download interrupted by signal", pct
                    try:
                        chunk = resp.read(_STREAM_CHUNK_BYTES)
                    except (OSError, http.client.HTTPException, TimeoutError) as exc:
                        out_fh.flush()
                        os.fsync(out_fh.fileno())
                        pct = int(total_written * 100 // size_limit) if size_limit > 0 else 0
                        return (
                            False,
                            "download_incomplete",
                            f"stream interrupted at {total_written} bytes: {exc}",
                            pct,
                        )
                    if not chunk:
                        break
                    total_written += len(chunk)
                    if space_limit_bytes is not None and total_written > space_limit_bytes:
                        out_fh.close()
                        with contextlib.suppress(OSError):
                            part_path.unlink()
                        return (
                            False,
                            "insufficient_space",
                            f"download exceeded free space reserve ({space_limit_bytes} bytes)",
                            None,
                        )
                    if total_written > size_limit:
                        out_fh.close()
                        with contextlib.suppress(OSError):
                            part_path.unlink()
                        return (
                            False,
                            "download_size_exceeded",
                            f"server sent more than signed limit ({size_limit} bytes)",
                            None,
                        )
                    out_fh.write(chunk)
                    session_bytes += len(chunk)
                    if on_progress is not None and size_limit > 0:
                        pct_now = min(99, int(total_written * 100 // size_limit))
                        if pct_now >= last_reported_pct + 5:
                            last_reported_pct = pct_now
                            on_progress(pct_now)

                    # Token-bucket pacing to honour SILVASONIC_UPDATE_RATE_LIMIT_KIB (R4).
                    expected_elapsed = session_bytes / float(bytes_per_sec)
                    actual_elapsed = monotonic() - session_start
                    if expected_elapsed > actual_elapsed:
                        sleep(expected_elapsed - actual_elapsed)

                out_fh.flush()
                os.fsync(out_fh.fileno())
        finally:
            if fd >= 0:
                os.close(fd)

    if expected_size is not None and total_written < expected_size:
        pct = int(total_written * 100 // expected_size) if expected_size > 0 else 0
        return (
            False,
            "download_incomplete",
            f"download truncated at {total_written}/{expected_size} bytes (resumable)",
            pct,
        )

    actual_sha = hash_file_sha256(part_path)
    if actual_sha != expected_sha256:
        with contextlib.suppress(OSError):
            part_path.unlink()
        return (
            False,
            "bundle_hash_mismatch",
            f"SHA-256 mismatch: got {actual_sha}, expected {expected_sha256}",
            None,
        )

    dir_fd = os.open(final_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.replace(part_path.name, final_path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return True, "ok", "downloaded and verified", 100


def _model_already_on_data(models_dir: Path, rel_path: str, expected_sha: str) -> bool:
    """Read-only check if a model already sits at ``models_dir / rel_path`` with matching hash."""
    try:
        root_resolved = models_dir.resolve()
        candidate = (models_dir / rel_path).resolve()
        if not candidate.is_relative_to(root_resolved):
            return False
        raw_path = models_dir / rel_path
        st = os.lstat(raw_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False
        return hash_file_sha256(raw_path) == expected_sha
    except OSError:
        return False


def _record_fetch_status(
    spool_dir: Path,
    *,
    now_iso: str,
    result: FetchResult,
    consecutive_failures: int,
    next_attempt_at: str | None,
    last_success: str | None,
) -> None:
    doc = {
        "schema_version": 1,
        "phase": result.phase,
        "reason": result.reason,
        "detail": result.detail,
        "offered_release": result.offered_release,
        "percent": result.percent,
        "bundle_ready": result.bundle_ready,
        "models_ready": result.models_ready,
        "bundle_sha256": result.bundle_sha256,
        "last_check": now_iso,
        "last_success": last_success,
        "consecutive_failures": consecutive_failures,
        "next_attempt_at": next_attempt_at,
    }
    _write_fetch_state(spool_dir, doc)


def run_fetch(
    env: FetchEnvironment,
    *,
    bypass_backoff: bool = False,
    stop_flag: threading.Event | None = None,
) -> FetchResult:
    """Execute the unprivileged Fetch half (R1, R2, R3, R4, R5)."""
    env.spool_dir.mkdir(parents=True, exist_ok=True)
    now = env.now_utc().astimezone(dt.UTC)
    now_iso = utc_now_iso(now)

    cfg = load_update_config(
        update_env_path=env.update_env_path,
        station_id_path=env.station_id_path,
        platform=env.platform,
    )
    prev_fetch = _read_fetch_state(env.spool_dir)
    raw_last_success = prev_fetch.get("last_success")
    last_success: str | None = raw_last_success if isinstance(raw_last_success, str) else None
    raw_prev_failures = prev_fetch.get("consecutive_failures")
    prev_failures: int = (
        raw_prev_failures
        if isinstance(raw_prev_failures, int) and not isinstance(raw_prev_failures, bool)
        else 0
    )
    raw_prev_next = prev_fetch.get("next_attempt_at")
    prev_next_raw: str | None = raw_prev_next if isinstance(raw_prev_next, str) else None

    if cfg.mode == "manual":
        res = FetchResult(
            phase="disabled",
            reason="mode_manual",
            detail="update mode is manual",
        )
        _record_fetch_status(
            env.spool_dir,
            now_iso=now_iso,
            result=res,
            consecutive_failures=0,
            next_attempt_at=None,
            last_success=last_success,
        )
        return res

    if not cfg.url_valid or cfg.url is None:
        res = FetchResult(
            phase="idle",
            reason="url_invalid",
            detail=cfg.url_error or "invalid SILVASONIC_UPDATE_URL",
        )
        _record_fetch_status(
            env.spool_dir,
            now_iso=now_iso,
            result=res,
            consecutive_failures=prev_failures,
            next_attempt_at=prev_next_raw,
            last_success=last_success,
        )
        return res

    if not bypass_backoff and prev_next_raw:
        next_dt = parse_rfc3339_utc(prev_next_raw)
        if next_dt is not None and now < next_dt:
            res = FetchResult(
                phase="idle",
                reason="backoff_waiting",
                detail=f"backing off until {prev_next_raw}",
            )
            return res

    if not env.is_clock_synced():
        res = FetchResult(
            phase="idle",
            reason="clock_unsynchronized",
            detail="system clock is not synchronized",
        )
        _record_fetch_status(
            env.spool_dir,
            now_iso=now_iso,
            result=res,
            consecutive_failures=prev_failures,
            next_attempt_at=prev_next_raw,
            last_success=last_success,
        )
        return res

    validated_url, url_err = validate_update_url(cfg.url)
    if validated_url is None:
        res = FetchResult(
            phase="idle",
            reason="url_invalid",
            detail=url_err or "invalid update URL",
        )
        _record_fetch_status(
            env.spool_dir,
            now_iso=now_iso,
            result=res,
            consecutive_failures=prev_failures,
            next_attempt_at=prev_next_raw,
            last_success=last_success,
        )
        return res

    allow_loopback_http = urllib.parse.urlsplit(validated_url).scheme.lower() == "http"
    opener = (
        env.opener
        if env.opener is not None
        else build_http_opener(
            allow_loopback_http=allow_loopback_http,
            ssl_context=env.ssl_context,
        )
    )
    running_rel = env.running_release()
    ua = build_user_agent(running_rel)
    channel_url = f"{validated_url}/v1/{cfg.platform}/{cfg.channel}.json"

    raw_channel, fetch_err_reason, fetch_detail = _fetch_channel_bytes(
        url=channel_url,
        user_agent=ua,
        opener=opener,
        timeout_s=env.http_timeout_s,
        monotonic=env.monotonic,
    )
    if raw_channel is None:
        new_failures = prev_failures + 1
        delay_s = compute_backoff_seconds(new_failures)
        next_try = utc_now_iso(now + dt.timedelta(seconds=delay_s))
        res = FetchResult(
            phase="idle",
            reason=fetch_err_reason or "fetch_failed",
            detail=fetch_detail,
        )
        _record_fetch_status(
            env.spool_dir,
            now_iso=now_iso,
            result=res,
            consecutive_failures=new_failures,
            next_attempt_at=next_try,
            last_success=last_success,
        )
        return res

    # Save raw signed channel envelope into spool so Apply can re-verify from scratch (D1).
    _write_spool_bytes_atomic(env.spool_dir / "channel.json", raw_channel)

    hints = read_fetch_hint(env.spool_dir)
    raw_seq_map = hints.get("sequences")
    seq_map: dict[str, Any] = raw_seq_map if isinstance(raw_seq_map, dict) else {}
    seq_k = sequence_key(validated_url, cfg.platform, cfg.channel)
    raw_hi = seq_map.get(seq_k)
    highest_seq = raw_hi if isinstance(raw_hi, int) and not isinstance(raw_hi, bool) else None
    raw_failed = hints.get("failed_releases")
    failed_releases: set[str] = (
        {r for r in raw_failed if isinstance(r, str)} if isinstance(raw_failed, list) else set()
    )

    judge_res: JudgeResult = judge_channel(
        raw_channel,
        keyring_path=env.keyring_path,
        expected_platform=cfg.platform,
        expected_channel=cfg.channel,
        running_release=running_rel,
        station_id=cfg.station_id,
        station_group=cfg.group,
        highest_sequence=highest_seq,
        failed_releases=failed_releases,
        now_utc=now,
        clock_synced=True,
        work_dir=env.spool_dir,
    )

    offered_rel = judge_res.payload.release if judge_res.payload is not None else None
    if not judge_res.document_accepted:
        new_failures = prev_failures + 1
        delay_s = compute_backoff_seconds(new_failures)
        next_try = utc_now_iso(now + dt.timedelta(seconds=delay_s))
        res = FetchResult(
            phase=judge_res.phase,
            reason=judge_res.reason,
            detail=judge_res.detail,
            offered_release=offered_rel,
            fetched_channel=True,
        )
        _record_fetch_status(
            env.spool_dir,
            now_iso=now_iso,
            result=res,
            consecutive_failures=new_failures,
            next_attempt_at=next_try,
            last_success=last_success,
        )
        return res

    # Channel was valid and accepted: reset backoff and record last_success.
    last_success = now_iso

    if judge_res.action != "update" or judge_res.payload is None:
        # Clean up any stale bundles/models no longer requested by the channel (R4).
        _cleanup_spool_bundles(env.spool_dir, keep_sha256=None)
        _cleanup_spool_models(env.spool_dir, keep_shas=set())
        res = FetchResult(
            phase=judge_res.phase,
            reason=judge_res.reason,
            detail=judge_res.detail,
            offered_release=offered_rel,
            fetched_channel=True,
        )
        _record_fetch_status(
            env.spool_dir,
            now_iso=now_iso,
            result=res,
            consecutive_failures=0,
            next_attempt_at=None,
            last_success=last_success,
        )
        return res

    if cfg.mode == "notify":
        _cleanup_spool_bundles(env.spool_dir, keep_sha256=None)
        _cleanup_spool_models(env.spool_dir, keep_shas=set())
        res = FetchResult(
            phase="idle",
            reason="notify_only",
            detail=f"update {offered_rel} available (notify mode)",
            offered_release=offered_rel,
            fetched_channel=True,
        )
        _record_fetch_status(
            env.spool_dir,
            now_iso=now_iso,
            result=res,
            consecutive_failures=0,
            next_attempt_at=None,
            last_success=last_success,
        )
        return res

    # Mode is auto and an update is available: enforce metered & free space before downloading (R4).
    payload = judge_res.payload
    bundle_sha = payload.bundle.sha256
    bundle_size = payload.bundle.size_bytes
    _cleanup_spool_bundles(env.spool_dir, keep_sha256=bundle_sha)

    final_bundle = env.spool_dir / "bundles" / f"{bundle_sha}.slot.tar"
    part_bundle = final_bundle.with_name(final_bundle.name + ".part")

    already_complete = False
    if final_bundle.is_file() and not final_bundle.is_symlink():
        with contextlib.suppress(OSError):
            if (
                final_bundle.stat().st_size == bundle_size
                and hash_file_sha256(final_bundle) == bundle_sha
            ):
                already_complete = True

    if not already_complete:
        if env.is_metered():
            res = FetchResult(
                phase="idle",
                reason="metered_connection",
                detail="refusing bundle download on metered NetworkManager connection",
                offered_release=offered_rel,
                fetched_channel=True,
                bundle_sha256=bundle_sha,
            )
            _record_fetch_status(
                env.spool_dir,
                now_iso=now_iso,
                result=res,
                consecutive_failures=0,
                next_attempt_at=None,
                last_success=last_success,
            )
            return res

        existing_part_size = (
            part_bundle.stat().st_size
            if part_bundle.is_file() and not part_bundle.is_symlink()
            else 0
        )
        space_ok, space_detail = _has_enough_space(
            env.disk_usage,
            env.spool_dir,
            remaining_bytes=max(0, bundle_size - existing_part_size),
        )
        if not space_ok:
            res = FetchResult(
                phase="idle",
                reason="insufficient_space",
                detail=space_detail,
                offered_release=offered_rel,
                fetched_channel=True,
                bundle_sha256=bundle_sha,
            )
            _record_fetch_status(
                env.spool_dir,
                now_iso=now_iso,
                result=res,
                consecutive_failures=0,
                next_attempt_at=None,
                last_success=last_success,
            )
            return res

        bundle_url = f"{validated_url}/v1/{cfg.platform}/{payload.bundle.path}"

        def _update_dl_progress(pct: int) -> None:
            _record_fetch_status(
                env.spool_dir,
                now_iso=now_iso,
                result=FetchResult(
                    phase="downloading",
                    reason="update_available",
                    detail=f"downloading {offered_rel}",
                    offered_release=offered_rel,
                    percent=pct,
                    fetched_channel=True,
                    bundle_sha256=bundle_sha,
                ),
                consecutive_failures=0,
                next_attempt_at=None,
                last_success=last_success,
            )

        dl_ok, dl_reason, dl_detail, dl_pct = _download_resumable_file(
            url=bundle_url,
            final_path=final_bundle,
            expected_sha256=bundle_sha,
            expected_size=bundle_size,
            max_size_bytes=bundle_size,
            rate_limit_kib=cfg.rate_limit_kib,
            user_agent=ua,
            opener=opener,
            timeout_s=env.http_timeout_s,
            monotonic=env.monotonic,
            sleep=env.sleep,
            stop_flag=stop_flag,
            on_progress=_update_dl_progress,
        )
        if not dl_ok:
            dl_phase: StatusPhase = "downloading" if dl_reason == "download_incomplete" else "idle"
            fail_count = 0 if dl_reason == "download_incomplete" else prev_failures + 1
            next_try = (
                utc_now_iso(now + dt.timedelta(seconds=compute_backoff_seconds(fail_count)))
                if fail_count > 0
                else None
            )
            res = FetchResult(
                phase=dl_phase,
                reason=dl_reason,
                detail=dl_detail,
                offered_release=offered_rel,
                percent=dl_pct,
                fetched_channel=True,
                bundle_sha256=bundle_sha,
            )
            _record_fetch_status(
                env.spool_dir,
                now_iso=now_iso,
                result=res,
                consecutive_failures=fail_count,
                next_attempt_at=next_try,
                last_success=last_success,
            )
            return res

    # Verify bundle signature & manifest to discover required models (R5).
    try:
        manifest = verify_and_read_bundle(
            final_bundle,
            keyring_path=env.keyring_path,
            now_utc=now,
            clock_synced=True,
            work_dir=env.spool_dir,
        )
    except BundleVerificationError as exc:
        with contextlib.suppress(OSError):
            final_bundle.unlink()
        res = FetchResult(
            phase="idle",
            reason="bundle_invalid",
            detail=str(exc),
            offered_release=offered_rel,
            fetched_channel=True,
            bundle_sha256=bundle_sha,
        )
        _record_fetch_status(
            env.spool_dir,
            now_iso=now_iso,
            result=res,
            consecutive_failures=prev_failures + 1,
            next_attempt_at=utc_now_iso(
                now + dt.timedelta(seconds=compute_backoff_seconds(prev_failures + 1))
            ),
            last_success=last_success,
        )
        return res

    needed_model_shas: set[str] = set()
    for model in manifest.models:
        if _model_already_on_data(env.models_dir, model.path, model.sha256):
            continue
        needed_model_shas.add(model.sha256)
        model_dst = env.spool_dir / "models" / model.sha256
        model_part = model_dst.with_name(model_dst.name + ".part")

        if model_dst.is_file() and not model_dst.is_symlink():
            with contextlib.suppress(OSError):
                if (
                    model.size_bytes is None or model_dst.stat().st_size == model.size_bytes
                ) and hash_file_sha256(model_dst) == model.sha256:
                    continue

        if env.is_metered():
            res = FetchResult(
                phase="idle",
                reason="metered_connection",
                detail=f"refusing model {model.id} download on metered connection",
                offered_release=offered_rel,
                bundle_ready=True,
                models_ready=False,
                fetched_channel=True,
                bundle_sha256=bundle_sha,
            )
            _record_fetch_status(
                env.spool_dir,
                now_iso=now_iso,
                result=res,
                consecutive_failures=0,
                next_attempt_at=None,
                last_success=last_success,
            )
            return res

        part_sz = (
            model_part.stat().st_size if model_part.is_file() and not model_part.is_symlink() else 0
        )
        rem_sz = max(0, (model.size_bytes or 0) - part_sz)
        space_ok, space_detail = _has_enough_space(
            env.disk_usage, env.spool_dir, remaining_bytes=rem_sz
        )
        if not space_ok:
            res = FetchResult(
                phase="idle",
                reason="insufficient_space",
                detail=space_detail,
                offered_release=offered_rel,
                bundle_ready=True,
                models_ready=False,
                fetched_channel=True,
                bundle_sha256=bundle_sha,
            )
            _record_fetch_status(
                env.spool_dir,
                now_iso=now_iso,
                result=res,
                consecutive_failures=0,
                next_attempt_at=None,
                last_success=last_success,
            )
            return res

        # L2: compute exact headroom above the 3 GiB / 5 % reserve so unsized models cannot
        # download past the reserve.
        d_total, d_free = env.disk_usage(env.spool_dir)
        reserve = max(
            MIN_FREE_BYTES_AFTER_DOWNLOAD, int(d_total * MIN_FREE_FRACTION_AFTER_DOWNLOAD)
        )
        model_space_limit = max(0, part_sz + max(0, d_free - reserve))

        model_url = f"{validated_url}/v1/models/{model.sha256}"
        m_ok, m_reason, m_detail, m_pct = _download_resumable_file(
            url=model_url,
            final_path=model_dst,
            expected_sha256=model.sha256,
            expected_size=model.size_bytes,
            max_size_bytes=DEFAULT_MAX_MODEL_BYTES,
            space_limit_bytes=model_space_limit,
            rate_limit_kib=cfg.rate_limit_kib,
            user_agent=ua,
            opener=opener,
            timeout_s=env.http_timeout_s,
            monotonic=env.monotonic,
            sleep=env.sleep,
            stop_flag=stop_flag,
        )
        if not m_ok:
            mapped_reason = (
                "model_hash_mismatch"
                if m_reason == "bundle_hash_mismatch"
                else (
                    m_reason
                    if m_reason in ("download_incomplete", "download_size_exceeded")
                    else "model_download_failed"
                )
            )
            res = FetchResult(
                phase="downloading" if mapped_reason == "download_incomplete" else "idle",
                reason=mapped_reason,
                detail=f"model {model.id}: {m_detail}",
                offered_release=offered_rel,
                percent=m_pct,
                bundle_ready=True,
                models_ready=False,
                fetched_channel=True,
                bundle_sha256=bundle_sha,
            )
            _record_fetch_status(
                env.spool_dir,
                now_iso=now_iso,
                result=res,
                consecutive_failures=0
                if mapped_reason == "download_incomplete"
                else prev_failures + 1,
                next_attempt_at=None,
                last_success=last_success,
            )
            return res

    _cleanup_spool_models(env.spool_dir, keep_shas=needed_model_shas)
    res = FetchResult(
        phase="idle",
        reason="update_available",
        detail=f"bundle and {len(needed_model_shas)} missing model(s) ready in spool",
        offered_release=offered_rel,
        bundle_ready=True,
        models_ready=True,
        percent=100,
        fetched_channel=True,
        bundle_sha256=bundle_sha,
    )
    _record_fetch_status(
        env.spool_dir,
        now_iso=now_iso,
        result=res,
        consecutive_failures=0,
        next_attempt_at=None,
        last_success=last_success,
    )
    return res
