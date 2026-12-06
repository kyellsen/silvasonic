"""Moved to :mod:`silvasonic.apikit.problems` (R3).

This name forwards until the Station API imports the module from there.
"""

from silvasonic.apikit.problems import (
    PROBLEM_MEDIA_TYPE,
    PROBLEM_TYPE_BASE,
    RETRY_AFTER_S,
    ApiError,
    field_error_code,
    field_errors,
    invalid_parameter,
    module_unavailable,
    not_found,
    pointer,
    problem_document,
    problem_response,
    register_problem_handlers,
)

__all__ = [
    "PROBLEM_MEDIA_TYPE",
    "PROBLEM_TYPE_BASE",
    "RETRY_AFTER_S",
    "ApiError",
    "field_error_code",
    "field_errors",
    "invalid_parameter",
    "module_unavailable",
    "not_found",
    "pointer",
    "problem_document",
    "problem_response",
    "register_problem_handlers",
]
