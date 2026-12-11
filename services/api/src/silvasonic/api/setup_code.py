"""CLI entry point for provisioning the station's one-time setup code (ADR-0034 §5.1).

::

    python -m silvasonic.api.setup_code [--path PATH] [--if-missing]

Creates a 100-bit setup code file with mode ``0600`` exclusively (never
overwriting an existing file) and prints the newly created code once to stdout
so an installer or Ansible playbook can display it to the station owner.  The
code is never written to logs.

Exit codes:
*   ``0``: created a new setup code (or regular file already existed with ``--if-missing``).
*   ``1``: filesystem error.
*   ``2``: missing or invalid arguments (neither ``--path`` nor
    ``SILVASONIC_API_SETUP_CODE_PATH`` set).
*   ``3``: setup code file already exists (without ``--if-missing``).
"""

from __future__ import annotations

import argparse
import contextlib
import sys
from collections.abc import Generator, Sequence
from pathlib import Path

import structlog
from silvasonic.api.auth.setup import SetupCodeExistsError, create_setup_code_file
from silvasonic.api.settings import setup_code_path_from_env

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_EXISTS = 3


def _non_empty_path(value: str) -> Path:
    if not value.strip():
        raise argparse.ArgumentTypeError("path must not be empty")
    return Path(value)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m silvasonic.api.setup_code",
        description="Provision the station's unique 100-bit setup code file (mode 0600).",
    )
    parser.add_argument(
        "--path",
        type=_non_empty_path,
        default=None,
        help="Destination file path (defaults to SILVASONIC_API_SETUP_CODE_PATH).",
    )
    parser.add_argument(
        "--if-missing",
        action="store_true",
        help="Exit 0 without modifying or printing anything if the file already exists.",
    )
    return parser


@contextlib.contextmanager
def _cli_logging_to_stderr() -> Generator[None]:
    """Route unconfigured structlog output to stderr so CLI stdout carries only the code."""
    if structlog.is_configured():
        yield
        return
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))
    try:
        yield
    finally:
        structlog.reset_defaults()


def main(argv: Sequence[str] | None = None) -> int:
    """Create the setup code file and print the generated code once to stdout."""
    parser = _parser()
    args = parser.parse_args(argv)

    target: Path | None = args.path or setup_code_path_from_env()
    if target is None:
        print(
            "Error: specify --path or set SILVASONIC_API_SETUP_CODE_PATH.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    with _cli_logging_to_stderr():
        try:
            code = create_setup_code_file(target)
        except SetupCodeExistsError:
            if args.if_missing:
                return EXIT_OK
            print(
                f"Refused: setup code file already exists at {target} (never overwritten).",
                file=sys.stderr,
            )
            return EXIT_EXISTS
        except OSError as exc:
            print(f"Error writing setup code file {target}: {exc}", file=sys.stderr)
            return EXIT_FAILED

    print(code)
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover — CLI entry point
    raise SystemExit(main())
