"""Read-only SQL validation for the DB Viewer custom query endpoint.

This module provides application-layer enforcement that rejects any mutating
SQL statement before it reaches SQLite.  It complements SQLite's own
``PRAGMA query_only = ON`` on the read-only station engine so both layers
enforce read-only access independently.
"""

from __future__ import annotations

import re
from typing import NamedTuple


class ReadOnlyQueryError(ValueError):
    """Raised when a SQL query is not permitted in read-only mode."""


class _Token(NamedTuple):
    kind: str
    value: str


# Read-only statement keywords allowed to start a query.
_ALLOWED_LEADING_KEYWORDS = frozenset({"SELECT", "WITH", "VALUES", "EXPLAIN", "PRAGMA"})

# Keywords that indicate a mutation, DDL change, database attachment, or
# transaction control statement.
_FORBIDDEN_KEYWORDS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "CREATE",
        "VACUUM",
        "ATTACH",
        "DETACH",
        "REINDEX",
        "BEGIN",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT",
        "RELEASE",
        "ANALYZE",
        "PRAGMA",
    }
)

# Read-only PRAGMAs that take no arguments (and must never be called with '=' or '()').
_NO_ARG_READ_ONLY_PRAGMAS = frozenset(
    {
        "APPLICATION_ID",
        "BUSY_TIMEOUT",
        "COLLATION_LIST",
        "COMPILE_OPTIONS",
        "DATABASE_LIST",
        "ENCODING",
        "FOREIGN_KEY_CHECK",
        "FOREIGN_KEYS",
        "FREELIST_COUNT",
        "FUNCTION_LIST",
        "INTEGRITY_CHECK",
        "JOURNAL_MODE",
        "MODULE_LIST",
        "PAGE_COUNT",
        "PAGE_SIZE",
        "PRAGMA_LIST",
        "QUERY_ONLY",
        "QUICK_CHECK",
        "SCHEMA_VERSION",
        "SYNCHRONOUS",
        "TABLE_LIST",
        "USER_VERSION",
    }
)

# Read-only inspection PRAGMAs that accept a table or index name argument.
_ARG_READ_ONLY_PRAGMAS = frozenset(
    {
        "FOREIGN_KEY_LIST",
        "INDEX_INFO",
        "INDEX_LIST",
        "INDEX_XINFO",
        "TABLE_INFO",
        "TABLE_XINFO",
    }
)

_TOKEN_RE = re.compile(
    r"""
    (?P<WS>\s+)
    | (?P<LINE_COMMENT>--[^\n]*)
    | (?P<BLOCK_COMMENT>/\*[\s\S]*?\*/)
    | (?P<UNCLOSED_COMMENT>/\*)
    | (?P<BLOB>[xX]'(?:[0-9a-fA-F]*)')
    | (?P<STRING>'(?:''|[^'])*')
    | (?P<UNCLOSED_STRING>')
    | (?P<DQUOTE>"(?:""|[^"])*")
    | (?P<BQUOTE>`(?:``|[^`])*`)
    | (?P<BRACKET>\[[^\]]*\])
    | (?P<NUMBER>[0-9]+(?:\.[0-9]*)?)
    | (?P<WORD>[A-Za-z_][A-Za-z0-9_$]*)
    | (?P<SYMBOL>.)
    """,
    re.VERBOSE,
)


def _tokenize(query: str) -> list[_Token]:
    """Tokenize SQL while stripping whitespace and comments."""
    tokens: list[_Token] = []
    for match in _TOKEN_RE.finditer(query):
        kind = match.lastgroup
        if kind in ("WS", "LINE_COMMENT", "BLOCK_COMMENT"):
            continue
        if kind == "UNCLOSED_COMMENT":
            raise ReadOnlyQueryError("Unterminated SQL block comment.")
        if kind == "UNCLOSED_STRING":
            raise ReadOnlyQueryError("Unterminated SQL string literal.")
        value = match.group()
        if kind == "WORD":
            tokens.append(_Token("WORD", value.upper()))
        elif kind in ("DQUOTE", "BQUOTE", "BRACKET"):
            tokens.append(_Token("IDENT", value))
        elif kind in ("STRING", "BLOB", "NUMBER"):
            tokens.append(_Token("LITERAL", value))
        else:
            tokens.append(_Token("SYMBOL", value))
    return tokens


def _validate_pragma(tokens: list[_Token]) -> None:
    """Allow only explicitly read-only inspection PRAGMAs."""
    rest = tokens[1:]
    if not rest:
        raise ReadOnlyQueryError("Read-only mode: incomplete PRAGMA statement.")

    # Reject any assignment form (PRAGMA name = value).
    if any(tok == _Token("SYMBOL", "=") for tok in rest):
        raise ReadOnlyQueryError("Read-only mode: write PRAGMA statements are not allowed.")

    # Optional schema prefix: PRAGMA main.table_info(...)
    idx = 0
    if (
        len(rest) >= 3
        and rest[0].kind in ("WORD", "IDENT")
        and rest[1] == _Token("SYMBOL", ".")
        and rest[2].kind == "WORD"
    ):
        idx = 2

    if idx >= len(rest) or rest[idx].kind != "WORD":
        raise ReadOnlyQueryError("Read-only mode: unsupported PRAGMA statement.")

    pragma_name = rest[idx].value
    tail = rest[idx + 1 :]

    if not tail:
        if pragma_name in _NO_ARG_READ_ONLY_PRAGMAS or pragma_name in _ARG_READ_ONLY_PRAGMAS:
            return
        raise ReadOnlyQueryError(f"Read-only mode: PRAGMA '{pragma_name}' is not allowed.")

    # Parenthesized form: PRAGMA name(arg) is only allowed for table/index
    # inspection PRAGMAs because SQLite treats PRAGMA setting(val) as a write.
    if (
        pragma_name in _ARG_READ_ONLY_PRAGMAS
        and len(tail) == 3
        and tail[0] == _Token("SYMBOL", "(")
        and tail[1].kind in ("WORD", "IDENT", "LITERAL")
        and tail[2] == _Token("SYMBOL", ")")
    ):
        return

    raise ReadOnlyQueryError(
        f"Read-only mode: write or unsupported PRAGMA '{pragma_name}' is not allowed."
    )


def _validate_statement(tokens: list[_Token]) -> None:
    """Validate a single tokenized SQL statement for read-only execution."""
    if not tokens:
        raise ReadOnlyQueryError("Empty SQL query.")

    first = tokens[0]
    if first.kind != "WORD":
        raise ReadOnlyQueryError("Read-only mode: SQL query must start with a read-only keyword.")

    keyword = first.value
    if keyword not in _ALLOWED_LEADING_KEYWORDS:
        raise ReadOnlyQueryError(f"Read-only mode: '{keyword}' statements are not allowed.")

    if keyword == "EXPLAIN":
        rest = tokens[1:]
        if (
            len(rest) >= 2
            and rest[0] == _Token("WORD", "QUERY")
            and rest[1] == _Token("WORD", "PLAN")
        ):
            rest = rest[2:]
        if not rest:
            raise ReadOnlyQueryError("Read-only mode: incomplete EXPLAIN statement.")
        _validate_statement(rest)
        return

    if keyword == "PRAGMA":
        _validate_pragma(tokens)
        return

    # SELECT, WITH, VALUES: reject any embedded mutating keywords (e.g.
    # CTEs with INSERT/UPDATE/DELETE/REPLACE).
    for i, token in enumerate(tokens):
        if token.kind != "WORD":
            continue
        if token.value in _FORBIDDEN_KEYWORDS:
            raise ReadOnlyQueryError(f"Read-only mode: '{token.value}' statements are not allowed.")
        # Allow SQLite's scalar replace(str, from, to) function while rejecting
        # REPLACE INTO DML statements.
        if token.value == "REPLACE":
            next_tok = tokens[i + 1] if i + 1 < len(tokens) else None
            if next_tok != _Token("SYMBOL", "("):
                raise ReadOnlyQueryError("Read-only mode: 'REPLACE' statements are not allowed.")


def validate_read_only_sql(query: str) -> str:
    """Validate that ``query`` is a single strictly read-only SQLite statement.

    Args:
        query: Raw SQL text submitted by the user.

    Returns:
        The stripped SQL query if it is read-only.

    Raises:
        ReadOnlyQueryError: If the query is empty, contains multiple
            statements, or attempts any mutation or write PRAGMA.
    """
    tokens = _tokenize(query)
    if not tokens:
        raise ReadOnlyQueryError("Empty SQL query.")

    # Allow a single optional trailing semicolon, but forbid multi-statement SQL.
    if tokens[-1] == _Token("SYMBOL", ";"):
        tokens = tokens[:-1]

    if any(tok == _Token("SYMBOL", ";") for tok in tokens):
        raise ReadOnlyQueryError("Read-only mode: multiple SQL statements are not allowed.")

    _validate_statement(tokens)
    return query.strip()
