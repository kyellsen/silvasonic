#!/usr/bin/env python3
"""Pull container images with retries using Podman (standard library only).

Without positional image references, discovers every external image the CI
pipeline needs from its single source of truth:

- Every external image named in a ``FROM`` or ``COPY --from=`` instruction of
  any ``Containerfile`` under ``services/``, ``central/`` or ``deploy/``.
- The test-service images declared in their test modules (Redis, MinIO, SFTP).
- The pinned Playwright browser image in ``web/scripts/e2e-container.mjs``
  (omitted with ``--no-browser``).

Images already present in the local Podman store are skipped. Missing images
are pulled concurrently with bounded retries, per-attempt timeouts, periodic
progress lines and configurable pauses.
"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import io
import re
import subprocess
import sys
import threading
import time
import tokenize
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: Directories scanned recursively for ``Containerfile``s.
CONTAINERFILE_ROOTS: tuple[str, ...] = ("services", "central", "deploy")
_SKIPPED_DIRS: frozenset[str] = frozenset({".venv", "node_modules", "__pycache__", ".tmp", ".git"})

#: Single-source Python constants naming external images started by tests.
TEST_IMAGE_CONSTANTS: tuple[tuple[str, str], ...] = (
    ("packages/test-utils/src/silvasonic/test_utils/containers.py", "REDIS_IMAGE"),
    ("services/processor/tests/integration/test_rclone_minio.py", "MINIO_IMAGE"),
    ("services/processor/tests/integration/test_rclone_sftp.py", "SFTP_IMAGE"),
)

#: Single-source script pinning the Playwright e2e browser image.
PLAYWRIGHT_PIN_SCRIPT = "web/scripts/e2e-container.mjs"

DEFAULT_ATTEMPTS = 3
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (5.0, 15.0)
DEFAULT_WORKERS = 4
DEFAULT_TIMEOUT_S = 600
DEFAULT_HEARTBEAT_S = 30

_ARG_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_PLAYWRIGHT_VERSION_RE = re.compile(r'const VERSION = "([^"]+)";')
_PLAYWRIGHT_IMAGE_RE = re.compile(r"const IMAGE = `([^`]+)`;")


def normalize_image_ref(ref: str) -> str:
    """Return the canonical registry-qualified OCI reference for ``ref``.

    Unqualified names without a registry component belong to Docker Hub:
    ``alpine:3.21`` becomes ``docker.io/library/alpine:3.21`` and
    ``org/tool:1`` becomes ``docker.io/org/tool:1``.
    """
    cleaned = ref.strip()
    if not cleaned:
        msg = "empty image reference"
        raise ValueError(msg)
    head, sep, _ = cleaned.partition("/")
    if not sep:
        return f"docker.io/library/{cleaned}"
    if "." in head or ":" in head or head == "localhost":
        return cleaned
    return f"docker.io/{cleaned}"


def _logical_lines(text: str) -> list[str]:
    """Join Dockerfile backslash continuations and drop comment/blank lines."""
    logical: list[str] = []
    current = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not current:
            if not stripped or stripped.startswith("#"):
                continue
        elif stripped.startswith("#"):
            # Comments inside a backslash continuation are ignored per Dockerfile rules.
            continue
        if stripped.endswith("\\"):
            current += stripped[:-1].rstrip() + " "
        else:
            current += stripped
            logical.append(current.strip())
            current = ""
    if current.strip():
        logical.append(current.strip())
    return logical


def _expand_args(token: str, args: Mapping[str, str]) -> str:
    """Expand ``$VAR`` and ``${VAR}`` placeholders using known ``ARG`` defaults."""

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        return args.get(name, match.group(0))

    return _ARG_VAR_RE.sub(_replace, token)


def _parse_arg_instruction(
    rest: str, target: dict[str, str], global_args: Mapping[str, str]
) -> None:
    """Record ``ARG NAME[=VALUE]`` entries into ``target``."""
    for item in rest.split():
        if "=" in item:
            name, value = item.split("=", 1)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            target[name] = value
        elif item in global_args:
            target[item] = global_args[item]


def containerfile_external_images(path: Path) -> list[str]:
    """Return every external image referenced by ``FROM`` or ``COPY --from=`` in ``path``.

    Internal build stages (``FROM <stage>``, ``COPY --from=<stage>``,
    ``COPY --from=<index>``) and ``FROM scratch`` are excluded.
    """
    global_args: dict[str, str] = {}
    stage_args: dict[str, str] = {}
    in_stage = False
    stages: set[str] = set()
    images: list[str] = []

    for line in _logical_lines(path.read_text(encoding="utf-8")):
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        instruction, rest = parts[0].upper(), parts[1].strip()

        if instruction == "ARG":
            if in_stage:
                _parse_arg_instruction(rest, stage_args, global_args)
            else:
                _parse_arg_instruction(rest, global_args, global_args)
            continue

        if instruction == "FROM":
            in_stage = True
            stage_args = {}
            tokens = rest.split()
            index = 0
            while index < len(tokens) and tokens[index].startswith("--"):
                index += 1
            if index >= len(tokens):
                continue
            raw_image = _expand_args(tokens[index], global_args)
            alias: str | None = None
            if index + 2 < len(tokens) and tokens[index + 1].upper() == "AS":
                alias = tokens[index + 2].lower()

            lowered = raw_image.lower()
            if lowered != "scratch" and lowered not in stages:
                if "$" in raw_image:
                    msg = f"{path}: unresolved ARG in FROM image {raw_image!r}"
                    raise ValueError(msg)
                images.append(normalize_image_ref(raw_image))
            if alias is not None:
                stages.add(alias)
            continue

        if instruction == "COPY":
            for token in rest.split():
                if not token.startswith("--"):
                    break
                if token.lower().startswith("--from="):
                    source = _expand_args(token[7:], {**global_args, **stage_args})
                    lowered = source.lower()
                    if source.isdigit() or lowered == "scratch" or lowered in stages:
                        continue
                    if "$" in source:
                        msg = f"{path}: unresolved ARG in COPY --from={source!r}"
                        raise ValueError(msg)
                    images.append(normalize_image_ref(source))

    return list(dict.fromkeys(images))


def iter_containerfiles(root: Path = PROJECT_ROOT) -> list[Path]:
    """Return every ``Containerfile`` under ``services/``, ``central/`` and ``deploy/``."""
    found: list[Path] = []
    for subdir in CONTAINERFILE_ROOTS:
        base = root / subdir
        if not base.is_dir():
            continue
        for path in base.rglob("Containerfile*"):
            if not path.is_file():
                continue
            if path.name != "Containerfile" and not path.name.startswith("Containerfile."):
                continue
            if _SKIPPED_DIRS.intersection(path.relative_to(root).parts):
                continue
            found.append(path)
    return sorted(found, key=lambda p: p.relative_to(root).as_posix())


def _read_constant_with_tokenize(source: str, name: str) -> str | None:
    """Fallback extractor for top-level string constants when host Python is older."""
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.type == tokenize.NAME and tok.string == name and tok.start[1] == 0:
            j = i + 1
            while j < len(tokens) and tokens[j].type in (tokenize.NL, tokenize.COMMENT):
                j += 1
            if j < len(tokens) and tokens[j].string == ":":
                # Skip simple type annotation up to '='.
                while j < len(tokens) and tokens[j].string != "=":
                    if tokens[j].type == tokenize.NEWLINE:
                        break
                    j += 1
            if j < len(tokens) and tokens[j].string == "=":
                j += 1
                parts: list[str] = []
                depth = 0
                while j < len(tokens):
                    cur = tokens[j]
                    if cur.string == "(":
                        depth += 1
                    elif cur.string == ")":
                        if depth == 0:
                            break
                        depth -= 1
                    elif cur.type == tokenize.STRING:
                        value = ast.literal_eval(cur.string)
                        if not isinstance(value, str):
                            return None
                        parts.append(value)
                    elif cur.type in (tokenize.NL, tokenize.COMMENT):
                        pass
                    elif cur.type == tokenize.NEWLINE and depth == 0:
                        break
                    else:
                        return None
                    j += 1
                if parts:
                    return "".join(parts)
        i += 1
    return None


def read_python_string_constant(path: Path, name: str) -> str:
    """Read a module-level string constant ``name`` from Python file ``path`` without importing."""
    source = path.read_text(encoding="utf-8")
    value: str | None = None
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        value = _read_constant_with_tokenize(source, name)
    else:
        for node in tree.body:
            if isinstance(node, ast.Assign):
                if (
                    any(isinstance(t, ast.Name) and t.id == name for t in node.targets)
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                ):
                    value = node.value.value
                    break
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == name
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                value = node.value.value
                break
    if value is None:
        msg = f"{path}: module-level string constant {name!r} not found"
        raise ValueError(msg)
    return normalize_image_ref(value)


def read_playwright_image(root: Path = PROJECT_ROOT) -> str:
    """Read the pinned Playwright browser image from ``web/scripts/e2e-container.mjs``."""
    script = root / PLAYWRIGHT_PIN_SCRIPT
    source = script.read_text(encoding="utf-8")
    version = _PLAYWRIGHT_VERSION_RE.search(source)
    image = _PLAYWRIGHT_IMAGE_RE.search(source)
    if version is None or image is None:
        msg = f"{script}: no VERSION or IMAGE constant to read the pinned Playwright image from"
        raise ValueError(msg)
    return normalize_image_ref(image.group(1).replace("${VERSION}", version.group(1)))


def pipeline_images(root: Path = PROJECT_ROOT, *, include_browser: bool = True) -> list[str]:
    """Return the deduplicated list of external images required by the CI pipeline."""
    images: list[str] = []
    for containerfile in iter_containerfiles(root):
        images.extend(containerfile_external_images(containerfile))
    for relative, constant in TEST_IMAGE_CONSTANTS:
        images.append(read_python_string_constant(root / relative, constant))
    if include_browser:
        images.append(read_playwright_image(root))
    return list(dict.fromkeys(images))


@dataclass(frozen=True)
class PullResult:
    """Outcome of ensuring one container image is present in the local Podman store."""

    image: str
    ok: bool
    skipped: bool
    attempts: int
    errors: tuple[str, ...] = ()


def _default_emit(line: str) -> None:
    print(line, flush=True)


def _format_error(stdout: str | None, stderr: str | None) -> str:
    lines = [
        *(stdout or "").splitlines(),
        *(stderr or "").splitlines(),
    ]
    non_empty = [line.strip() for line in lines if line.strip()]
    return " | ".join(non_empty) if non_empty else "no output"


def _format_seconds(seconds: float) -> str:
    rounded = int(seconds)
    return str(rounded) if seconds == rounded else f"{seconds:g}"


def _run_pull_attempt(
    image: str,
    *,
    attempt: int,
    attempts: int,
    timeout_s: float,
    heartbeat_s: float,
    emit: Callable[[str], None],
) -> subprocess.CompletedProcess[str]:
    stop_heartbeat = threading.Event()
    heartbeat_thread: threading.Thread | None = None
    if heartbeat_s > 0:

        def _heartbeat() -> None:
            started = time.monotonic()
            while not stop_heartbeat.wait(heartbeat_s):
                elapsed = int(time.monotonic() - started)
                emit(f"… {image} (still pulling, attempt {attempt}/{attempts}, {elapsed} s)")

        heartbeat_thread = threading.Thread(target=_heartbeat, daemon=True)
        heartbeat_thread.start()
    try:
        return subprocess.run(
            ["podman", "pull", image],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_s,
        )
    finally:
        stop_heartbeat.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join()


def image_exists(image: str) -> bool:
    """Return True if ``image`` is already present in the local Podman store."""
    result = subprocess.run(
        ["podman", "image", "exists", image],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def pull_image(
    image: str,
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    retry_delays: Sequence[float] = DEFAULT_RETRY_DELAYS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    heartbeat_s: float = DEFAULT_HEARTBEAT_S,
    sleep: Callable[[float], None] = time.sleep,
    emit: Callable[[str], None] = _default_emit,
) -> PullResult:
    """Ensure ``image`` is in the local Podman store, retrying failed or stalled pulls."""
    if attempts < 1:
        msg = f"attempts must be >= 1, got {attempts}"
        raise ValueError(msg)
    if timeout_s <= 0:
        msg = f"timeout_s must be > 0, got {timeout_s}"
        raise ValueError(msg)
    if heartbeat_s < 0:
        msg = f"heartbeat_s must be >= 0, got {heartbeat_s}"
        raise ValueError(msg)
    if image_exists(image):
        emit(f"✓ {image} (already in store)")
        return PullResult(image=image, ok=True, skipped=True, attempts=0)

    errors: list[str] = []
    for attempt in range(1, attempts + 1):
        try:
            result = _run_pull_attempt(
                image,
                attempt=attempt,
                attempts=attempts,
                timeout_s=timeout_s,
                heartbeat_s=heartbeat_s,
                emit=emit,
            )
        except subprocess.TimeoutExpired as exc:
            limit = exc.timeout if isinstance(exc.timeout, int | float) else timeout_s
            detail = f"timed out after {_format_seconds(limit)} s"
            errors.append(detail)
            emit(f"✗ {image} (attempt {attempt}/{attempts}): {detail}")
        else:
            if result.returncode == 0:
                note = f" (attempt {attempt}/{attempts})" if attempt > 1 else ""
                emit(f"✓ {image}{note}")
                return PullResult(
                    image=image,
                    ok=True,
                    skipped=False,
                    attempts=attempt,
                    errors=tuple(errors),
                )
            detail = _format_error(result.stdout, result.stderr)
            errors.append(detail)
            emit(f"✗ {image} (attempt {attempt}/{attempts}, exit {result.returncode}): {detail}")
        if attempt < attempts and retry_delays:
            delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
            if delay > 0:
                sleep(delay)

    return PullResult(
        image=image,
        ok=False,
        skipped=False,
        attempts=attempts,
        errors=tuple(errors),
    )


def pull_images(
    images: Sequence[str],
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    retry_delays: Sequence[float] = DEFAULT_RETRY_DELAYS,
    workers: int = DEFAULT_WORKERS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    heartbeat_s: float = DEFAULT_HEARTBEAT_S,
    sleep: Callable[[float], None] = time.sleep,
    emit: Callable[[str], None] = _default_emit,
) -> list[PullResult]:
    """Pull ``images`` concurrently with Podman, preserving input order in the results."""
    if attempts < 1:
        msg = f"attempts must be >= 1, got {attempts}"
        raise ValueError(msg)
    if workers < 1:
        msg = f"workers must be >= 1, got {workers}"
        raise ValueError(msg)
    if timeout_s <= 0:
        msg = f"timeout_s must be > 0, got {timeout_s}"
        raise ValueError(msg)
    if heartbeat_s < 0:
        msg = f"heartbeat_s must be >= 0, got {heartbeat_s}"
        raise ValueError(msg)

    unique = list(dict.fromkeys(images))
    if not unique:
        return []

    lock = threading.Lock()

    def locked_emit(line: str) -> None:
        with lock:
            emit(line)

    max_workers = min(workers, len(unique))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                pull_image,
                image,
                attempts=attempts,
                retry_delays=retry_delays,
                timeout_s=timeout_s,
                heartbeat_s=heartbeat_s,
                sleep=sleep,
                emit=locked_emit,
            ): image
            for image in unique
        }
        by_image: dict[str, PullResult] = {}
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            by_image[result.image] = result
    return [by_image[image] for image in unique]


def _parse_delays(raw: str) -> tuple[float, ...]:
    if not raw.strip():
        return ()
    delays: list[float] = []
    for part in raw.split(","):
        value = float(part.strip())
        if value < 0:
            msg = f"retry delay must be >= 0, got {value}"
            raise argparse.ArgumentTypeError(msg)
        delays.append(value)
    return tuple(delays)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Pull container images with Podman, skipping stored images and retrying failures."
        )
    )
    parser.add_argument(
        "images",
        nargs="*",
        help=(
            "Explicit image references to pull; defaults to all pipeline images in this repository."
        ),
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Omit the Playwright browser image when discovering pipeline images.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Print the resolved image list and exit without pulling.",
    )
    parser.add_argument(
        "--attempts",
        type=int,
        default=DEFAULT_ATTEMPTS,
        help=f"Maximum pull attempts per image (default: {DEFAULT_ATTEMPTS}).",
    )
    parser.add_argument(
        "--retry-delays",
        type=_parse_delays,
        default=DEFAULT_RETRY_DELAYS,
        help="Comma-separated pause durations in seconds between attempts (default: 5,15).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"Maximum concurrent pulls (default: {DEFAULT_WORKERS}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"Per-attempt pull timeout in seconds (default: {DEFAULT_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--heartbeat",
        type=float,
        default=DEFAULT_HEARTBEAT_S,
        help=(
            "Seconds between progress lines while an attempt runs; "
            f"0 disables (default: {DEFAULT_HEARTBEAT_S})."
        ),
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    root: Path = PROJECT_ROOT,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """CLI entry point: exit 0 when all images are in the store, else 1."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.attempts < 1:
        parser.error("--attempts must be >= 1")
    if args.workers < 1:
        parser.error("--workers must be >= 1")
    if args.timeout <= 0:
        parser.error("--timeout must be > 0")
    if args.heartbeat < 0:
        parser.error("--heartbeat must be >= 0")
    if args.no_browser and args.images:
        parser.error("--no-browser cannot be combined with explicit image arguments")

    if args.images:
        cleaned = [ref.strip() for ref in args.images]
        if any(not ref for ref in cleaned):
            parser.error("image references must not be empty")
        targets = list(dict.fromkeys(cleaned))
    else:
        targets = pipeline_images(root, include_browser=not args.no_browser)

    if args.list:
        for image in targets:
            print(image)
        return 0

    results = pull_images(
        targets,
        attempts=args.attempts,
        retry_delays=args.retry_delays,
        workers=args.workers,
        timeout_s=args.timeout,
        heartbeat_s=args.heartbeat,
        sleep=sleep,
    )
    failed = [result for result in results if not result.ok]
    if failed:
        print(
            f"Failed to pull {len(failed)} image(s) after {args.attempts} attempt(s):",
            file=sys.stderr,
            flush=True,
        )
        for result in failed:
            print(f"  - {result.image}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
