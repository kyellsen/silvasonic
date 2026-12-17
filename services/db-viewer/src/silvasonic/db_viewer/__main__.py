import logging
import os
import tomllib
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

import polars as pl
import uvicorn
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from silvasonic.core.database import create_station_engine
from silvasonic.core.settings import DatabaseSettings
from silvasonic.db_viewer.sql_guard import ReadOnlyQueryError, validate_read_only_sql
from sqlalchemy import CursorResult, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

TABLES = [
    "recordings",
    "detections",
    "uploads",
    "microphones",
    "settings",
    "microphone_profiles",
    "species",
    "environment_sources",
    "environment_series",
    "environment_observations",
    "environment_fetches",
    "users",
]

# Default sort column for WITHOUT ROWID tables listed in TABLES (all others use rowid).
DEFAULT_SORT: dict[str, str] = {
    "environment_observations": "observed_at",
}

# Configure minimal logging
logger = logging.getLogger("silvasonic.db_viewer")

# Locate pyproject.toml for dynamic versioning
try:
    # 1. Try env var or container root
    _pyproject_path = Path(os.environ.get("SILVASONIC_REPO_PATH", "/app")) / "pyproject.toml"
    if not _pyproject_path.exists():
        # 2. Try traversing upwards from __file__
        _curr = Path(__file__).resolve()
        while _curr.parent != _curr:
            if (_curr / "pyproject.toml").exists() and (_curr / "ROADMAP.md").exists():
                _pyproject_path = _curr / "pyproject.toml"
                break
            _curr = _curr.parent

    with open(_pyproject_path, "rb") as f:
        _app_version = tomllib.load(f)["project"]["version"]
except Exception as e:
    logger.warning(f"Could not load version from pyproject.toml: {e}")
    _app_version = "unknown"


@lru_cache(maxsize=1)
def _get_read_only_engine() -> AsyncEngine:
    """Create the read-only station database engine lazily on first use."""
    settings = DatabaseSettings()
    return create_station_engine(
        settings.SILVASONIC_DB_PATH,
        echo=os.getenv("SILVASONIC_SQL_ECHO", "False").lower() == "true",
        read_only=True,
    )


@lru_cache(maxsize=1)
def _get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Create the read-only async session factory lazily on first use."""
    return async_sessionmaker(
        bind=_get_read_only_engine(),
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )


async def get_db() -> AsyncGenerator[AsyncSession]:
    """FastAPI dependency yielding a strictly read-only database session."""
    async with _get_session_factory()() as session:
        yield session


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    """Dispose the read-only database engine cleanly on shutdown."""
    try:
        yield
    finally:
        if _get_read_only_engine.cache_info().currsize:
            await _get_read_only_engine().dispose()
        _get_read_only_engine.cache_clear()
        _get_session_factory.cache_clear()


# Initialize FastAPI App
root_path = os.getenv("SILVASONIC_API_ROOT_PATH", "")
app = FastAPI(
    title="Silvasonic DB Viewer",
    description="Read-only diagnostic view for the Silvasonic Database",
    version=_app_version,
    root_path=root_path,
    lifespan=lifespan,
)


# Paths
_HERE = Path(__file__).parent
_TEMPLATES_DIR = _HERE / "templates"
_STATIC_DIR = _HERE / "static"

# Static files for CSS and vendored JS
if _STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

# Jinja2 Templates setup
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


@app.get("/healthy", tags=["ops"])
async def healthy() -> dict[str, str]:
    """Standard health check endpoint."""
    return {"status": "ok", "service": "db-viewer"}


@app.get("/", response_class=HTMLResponse)
async def index(
    request: Request,
    active_table: str | None = None,
    sort_by: str | None = None,
    sort_order: str = "desc",
    interval: int = 5,
    limit: int = 50,
) -> HTMLResponse:
    """Render the main shell layout with the sidebar."""
    # Default to first table if none selected or invalid
    if not active_table or active_table not in TABLES:
        active_table = TABLES[0]

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "app_title": app.title,
            "app_version": app.version,
            "tables": TABLES,
            "active_table": active_table,
            "sort_by": sort_by or "",
            "sort_order": sort_order,
            "interval": interval,
            "limit": limit,
            "root_path": request.scope.get("root_path", ""),
        },
    )


@app.get("/snippets/table/{table_name}", response_class=HTMLResponse)
async def get_table_snippet(
    request: Request,
    table_name: str,
    sort_by: str | None = None,
    sort_order: str = "desc",
    interval: int = 5,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Fetch the latest rows (default 50) from the given table generically.

    Returns only the HTML snippet for HTMX.
    """
    # Prevent basic SQL injection by validating table name against allowlist
    if table_name not in TABLES:
        return HTMLResponse(
            content="<div class='alert alert-error'>Invalid table</div>", status_code=400
        )

    try:
        # Build query dynamically
        query_str = f"SELECT * FROM {table_name}"
        order_dir = "ASC" if sort_order.lower() == "asc" else "DESC"

        # Sort by sort_by only if it looks like a valid identifier (basic
        # protection). Otherwise sort by rowid on rowid tables, or by the
        # declared default column for WITHOUT ROWID tables, so DESC shows the
        # newest rows as they arrive.
        if sort_by and sort_by.isidentifier():
            query_str += f" ORDER BY {sort_by} {order_dir}"
        else:
            default_sort = DEFAULT_SORT.get(table_name, "rowid")
            query_str += f" ORDER BY {default_sort} {order_dir}"

        # Ensure limit is a positive integer
        safe_limit = limit if isinstance(limit, int) and limit > 0 else 50
        query_str += f" LIMIT {safe_limit}"
        query = text(query_str)
        result = await db.execute(query)

        # Result is an iterable of SQLAlchemy rows
        rows = result.mappings().all()

        # Extract column names from the first row, or use keys() if no data
        columns = list(result.keys()) if result.keys() else []

        return templates.TemplateResponse(
            request=request,
            name="table_snippet.html",
            context={
                "table_name": table_name,
                "columns": columns,
                "rows": rows,
                "sort_by": sort_by,
                "sort_order": sort_order,
                "interval": interval,
                "limit": limit,
                "root_path": request.scope.get("root_path", ""),
            },
        )
    except Exception as e:
        logger.error(f"Error fetching table {table_name}: {e}")
        return HTMLResponse(
            content=f"<div class='alert alert-error'>Error: {e!s}</div>", status_code=500
        )


@app.get("/export/{table_name}")
async def export_table(
    table_name: str, fmt: str = "csv", db: AsyncSession = Depends(get_db)
) -> Response:
    """Export the current table to CSV, JSON, or Parquet."""
    if table_name not in TABLES:
        return Response(content="Invalid table", status_code=400)

    if fmt not in ["csv", "json", "parquet"]:
        return Response(content="Invalid format", status_code=400)

    try:
        # Fetch all data unconditionally for export
        query = text(f"SELECT * FROM {table_name}")
        result = await db.execute(query)
        rows = result.mappings().all()

        # Clean data for Polars (convert UUIDs, dicts, lists to strings)
        import json

        cleaned_rows = []
        for row in rows:
            c = {}
            for k, v in row.items():
                if isinstance(v, uuid.UUID):
                    c[k] = str(v)
                elif isinstance(v, (dict, list)):
                    c[k] = json.dumps(v)
                else:
                    c[k] = v
            cleaned_rows.append(c)

        # Create Polars DataFrame
        # Setting strict=False and catching potential errors just in case
        df = pl.DataFrame(cleaned_rows, strict=False)

        if fmt == "csv":
            data = df.write_csv().encode("utf-8")
            media_type = "text/csv"
        elif fmt == "json":
            data = df.write_json().encode("utf-8")
            media_type = "application/json"
        elif fmt == "parquet":
            from io import BytesIO

            buf = BytesIO()
            df.write_parquet(buf)
            data = buf.getvalue()
            media_type = "application/vnd.apache.parquet"

        headers = {"Content-Disposition": f"attachment; filename={table_name}.{fmt}"}
        return Response(content=data, media_type=media_type, headers=headers)

    except Exception as e:
        logger.error(f"Export error for {table_name}: {e}")
        return Response(content=f"Error exporting data: {e!s}", status_code=500)


@app.get("/query", response_class=HTMLResponse)
async def query_page(request: Request) -> HTMLResponse:
    """Render the custom SQL query page."""
    return templates.TemplateResponse(
        request=request,
        name="query.html",
        context={
            "app_title": app.title,
            "app_version": app.version,
            "tables": TABLES,
            "root_path": request.scope.get("root_path", ""),
        },
    )


@app.post("/query/execute", response_class=HTMLResponse)
async def execute_query(
    request: Request,
    query: str = Form(...),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Execute a read-only custom SQL query and return the results snippet."""
    if not query.strip():
        return HTMLResponse(
            content="<div class='alert alert-warning'>Empty query</div>", status_code=400
        )

    try:
        validated_query = validate_read_only_sql(query)
    except ReadOnlyQueryError as e:
        logger.warning("Rejected non-read-only SQL query: %s", e)
        return templates.TemplateResponse(
            request=request,
            name="query_results.html",
            context={
                "success": False,
                "error": str(e),
            },
            status_code=403,
        )

    try:
        sql_text = text(validated_query)
        result = await db.execute(sql_text)
        cursor = cast(CursorResult[Any], result)

        if cursor.returns_rows:
            rows = cursor.mappings().all()
            columns = list(cursor.keys()) if cursor.keys() else []
            await db.rollback()
            return templates.TemplateResponse(
                request=request,
                name="query_results.html",
                context={
                    "success": True,
                    "returns_rows": True,
                    "columns": columns,
                    "rows": rows,
                },
            )

        await db.rollback()
        return templates.TemplateResponse(
            request=request,
            name="query_results.html",
            context={
                "success": True,
                "returns_rows": False,
                "rowcount": 0,
            },
        )

    except Exception as e:
        logger.error(f"Error executing custom query: {e}")
        await db.rollback()
        return templates.TemplateResponse(
            request=request,
            name="query_results.html",
            context={
                "success": False,
                "error": str(e),
            },
            status_code=400,
        )


if __name__ == "__main__":
    uvicorn.run(
        "silvasonic.db_viewer.__main__:app",
        host="0.0.0.0",
        port=8002,
        reload=False,
        log_level="info",
        root_path=root_path,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
