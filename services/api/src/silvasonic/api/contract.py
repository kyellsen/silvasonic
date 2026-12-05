"""The operations the contract reserves for features this station lacks.

The contract marks such an operation ``x-maturity: planned`` and says how a
station without the feature answers it: ``404`` with the code
``module_unavailable``.  A path the contract does not know at all stays
``not_found``, so a client can tell "this station cannot do that" from
"wrong address".

The list is read from the contract itself (``docs/api/openapi.yaml``) when
the API starts, never kept by hand: an operation the contract adds, moves to
``core`` or drops changes the answer without a change here.  An operation
the service serves never reaches this list — its route answers first.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import structlog
import yaml

logger = structlog.get_logger()

#: HTTP methods an OpenAPI path item may hold.
HTTP_METHODS = frozenset({"get", "put", "post", "delete", "patch", "head", "options"})

_PARAMETER = re.compile(r"\{[^/{}]+\}")


def planned_operations(contract: Mapping[str, Any]) -> list[tuple[str, str]]:
    """``(METHOD, path template)`` of every ``x-maturity: planned`` operation."""
    return [
        (method.upper(), path)
        for path, item in contract.get("paths", {}).items()
        for method, operation in item.items()
        if method in HTTP_METHODS
        and isinstance(operation, Mapping)
        and operation.get("x-maturity") == "planned"
    ]


def path_pattern(prefix: str, template: str) -> re.Pattern[str]:
    """A pattern matching the paths ``template`` names; a parameter is one segment."""
    pieces = _PARAMETER.split(template)
    return re.compile(re.escape(prefix) + "[^/]+".join(re.escape(piece) for piece in pieces))


@dataclass(frozen=True)
class ReservedOperations:
    """Operations to answer ``module_unavailable``."""

    patterns: tuple[tuple[str, re.Pattern[str]], ...] = ()

    @classmethod
    def of(cls, operations: Iterable[tuple[str, str]], prefix: str) -> ReservedOperations:
        """The reserved ``operations`` (``METHOD``, template) under ``prefix``."""
        return cls(tuple((method, path_pattern(prefix, path)) for method, path in operations))

    def reserves(self, method: str, path: str) -> bool:
        """Whether ``method`` on ``path`` is a reserved operation."""
        return any(
            method == reserved and pattern.fullmatch(path) for reserved, pattern in self.patterns
        )


@cache
def _read_planned(contract_path: Path, _version: int) -> tuple[tuple[str, str], ...]:
    """The planned operations of one version (mtime) of the contract file."""
    return tuple(planned_operations(yaml.safe_load(contract_path.read_text(encoding="utf-8"))))


def load_reserved(contract_path: Path, prefix: str) -> ReservedOperations:
    """The planned operations of the contract at ``contract_path``.

    A contract that cannot be read is logged and leaves the list empty:
    those requests are then ``not_found``, and everything else works.
    """
    try:
        operations = _read_planned(contract_path, contract_path.stat().st_mtime_ns)
    except (OSError, yaml.YAMLError, AttributeError) as exc:
        logger.error("api.contract_unreadable", path=str(contract_path), error=str(exc))
        return ReservedOperations()
    logger.info("api.reserved_operations", count=len(operations))
    return ReservedOperations.of(operations, prefix)
