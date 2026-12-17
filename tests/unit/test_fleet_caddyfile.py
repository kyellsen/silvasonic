"""Unit tests for the fleet server Caddyfile and deploy template (ADR-0047, R1).

In stage 1 on a VM, the public DNS name serves stations and outside health
probes only (the public listener on port 8000). The admin listener (Console
and token management, port 8001) gets no public address and no ``basic_auth``
block in ``deploy/fleet/Caddyfile``; people reach it over the tailnet via
``tailscale serve`` (``docs/deployment/fleet_server.md`` §2).
"""

from __future__ import annotations

import importlib
import json
import re
import sys
from pathlib import Path

import ci
import pytest
import yaml
from fastapi import FastAPI
from silvasonic.core.schemas.fleet import MAX_REPORT_BYTES, StationReport
from silvasonic.fleet.routes import public_router
from silvasonic.fleet.settings import FleetServerSettings

_ROOT = Path(__file__).resolve().parents[2]
_DEPLOY = _ROOT / "deploy" / "fleet"
_CADDYFILE = _DEPLOY / "Caddyfile"
_COMPOSE = _DEPLOY / "compose.yml"
_ENV_EXAMPLE = _DEPLOY / ".env.example"


def _strip_comments(text: str) -> list[str]:
    """Return non-empty lines with ``#`` comments removed."""
    active: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            active.append(line)
    return active


def _site_block_lines(active: list[str]) -> tuple[str, list[str]]:
    """Split global options block from the single public site block."""
    # Expect global block `{ ... }` followed by `<host> { ... }`.
    blocks: list[tuple[str, list[str]]] = []
    header = ""
    body: list[str] = []
    depth = 0
    for line in active:
        opens = line.count("{")
        closes = line.count("}")
        if depth == 0:
            header = line.split("{", 1)[0].strip()
            body = []
            depth += opens - closes
            if depth == 0:
                blocks.append((header, body))
        else:
            depth += opens - closes
            if depth == 0:
                blocks.append((header, body))
            else:
                body.append(line)
    assert depth == 0, "Unbalanced braces in deploy/fleet/Caddyfile"
    site_blocks = [(h, b) for h, b in blocks if h]
    assert len(site_blocks) == 1, f"Expected one public site block, found {len(site_blocks)}"
    return site_blocks[0]


def _extract_handle_blocks(site_lines: list[str]) -> dict[str, list[str]]:
    """Extract top-level ``handle`` blocks inside the public site block."""
    handles: dict[str, list[str]] = {}
    current_header: str | None = None
    body: list[str] = []
    depth = 0
    for line in site_lines:
        opens = line.count("{")
        closes = line.count("}")
        if depth == 0:
            if line.startswith("handle") and line.endswith("{"):
                header = line.removesuffix("{").strip()
                assert header not in handles, f"Duplicate handle block {header!r}"
                current_header = header
                body = []
                depth = opens - closes
            else:
                depth += opens - closes
        else:
            depth += opens - closes
            if depth == 0:
                if current_header is not None:
                    handles[current_header] = body
                    current_header = None
            elif current_header is not None:
                body.append(line)
    assert depth == 0, "Unbalanced braces inside public site block"
    return handles


def _public_route_paths() -> set[str]:
    """Every path mounted on the public listener, read from OpenAPI (FastAPI 0.165)."""
    app = FastAPI()
    app.include_router(public_router)
    return set(app.openapi()["paths"])


@pytest.mark.unit
class TestFleetCaddyfile:
    """The public Caddyfile serves only the public listener and carries no basic_auth."""

    def test_no_basic_auth_or_bcrypt_placeholder(self) -> None:
        raw = _CADDYFILE.read_text(encoding="utf-8")
        active = _strip_comments(raw)

        assert all("basic_auth" not in line for line in active), (
            "deploy/fleet/Caddyfile must not define basic_auth"
        )
        assert "basic_auth" not in raw
        assert "<bcrypt hash" not in raw
        assert "deploy/fleet/Caddyfile" in ci.CADDYFILES
        assert ci.CADDYFILES["deploy/fleet/Caddyfile"] == {}

    def test_no_upstream_to_admin_listener_port(self) -> None:
        settings = FleetServerSettings()
        admin_port = settings.ADMIN_PORT
        public_port = settings.PORT
        active = _strip_comments(_CADDYFILE.read_text(encoding="utf-8"))
        _, site_lines = _site_block_lines(active)

        proxies = [line for line in site_lines if line.startswith("reverse_proxy ")]
        assert proxies == [f"reverse_proxy 127.0.0.1:{public_port}"]
        assert all(f":{admin_port}" not in line for line in active), (
            f"Active Caddyfile must not reference admin listener port {admin_port}"
        )

    def test_public_site_block_proxies_only_public_listener_paths_and_returns_404_elsewhere(
        self,
    ) -> None:
        public_port = FleetServerSettings().PORT
        active = _strip_comments(_CADDYFILE.read_text(encoding="utf-8"))
        _, site_lines = _site_block_lines(active)

        matchers = [line for line in site_lines if line.startswith("@station path ")]
        assert len(matchers) == 1, "Expected one @station path matcher"
        allowed_paths = set(matchers[0].removeprefix("@station path ").split())
        assert allowed_paths == _public_route_paths()

        handles = _extract_handle_blocks(site_lines)
        assert set(handles) == {"handle @station", "handle"}

        station_block = handles["handle @station"]
        expected_kib = MAX_REPORT_BYTES // 1024
        assert f"max_size {expected_kib}KiB" in station_block
        assert f"reverse_proxy 127.0.0.1:{public_port}" in station_block
        assert all(not line.startswith("respond ") for line in station_block)

        fallback_block = handles["handle"]
        assert fallback_block == ["respond 404"]
        assert all("reverse_proxy" not in line for line in fallback_block)
        assert all("basic_auth" not in line for line in fallback_block)

        global_text = "\n".join(active)
        for directive in ("read_header ", "read_body ", "idle "):
            assert directive in global_text

    def test_compose_proxy_does_not_reference_removed_login_block(self) -> None:
        raw = _COMPOSE.read_text(encoding="utf-8")
        compose = yaml.safe_load(raw)
        proxy = compose["services"]["proxy"]

        assert proxy["profiles"] == ["proxy"]
        assert proxy["network_mode"] == "host"
        assert "./Caddyfile:/etc/caddy/Caddyfile:ro,z" in proxy["volumes"]
        assert "login for people" not in raw.lower()
        assert "basic_auth" not in raw

    def test_env_example_admin_hostnames_excludes_public_caddy_host(self) -> None:
        active = _strip_comments(_CADDYFILE.read_text(encoding="utf-8"))
        public_host, _ = _site_block_lines(active)
        env_text = _ENV_EXAMPLE.read_text(encoding="utf-8")
        match = re.search(
            r"^SILVASONIC_FLEET_SERVER_ADMIN_HOSTNAMES=(.*)$",
            env_text,
            flags=re.MULTILINE,
        )
        assert match is not None
        hostnames = {h.strip() for h in match.group(1).split(",") if h.strip()}
        assert public_host not in hostnames

    def test_system_body_limit_report_builder_validates_and_pads_to_limit(self) -> None:
        """Pure helper of ``tests/system/test_fleet_proxy_body_limit.py`` yields valid reports."""
        root_str = str(_ROOT)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)
        mod = importlib.import_module("tests.system.test_fleet_proxy_body_limit")

        first = mod._example_report()
        second = mod._example_report()
        assert first["id"] != second["id"]

        validated = StationReport.model_validate(first)
        assert validated.station.name == "Garten Nord"
        assert validated.detection_timeline is not None
        assert len(validated.detection_timeline.items) == 2

        over = mod._example_report()
        over["station"]["padding"] = ""
        overhead = len(json.dumps(over).encode())
        over["station"]["padding"] = "x" * (MAX_REPORT_BYTES - overhead + 1)
        over_body = json.dumps(over).encode()
        assert len(over_body) == MAX_REPORT_BYTES + 1
        assert StationReport.model_validate(over).station.id == validated.station.id

        rendered = mod._rendered_caddyfile(18080, 18000)
        assert "http://127.0.0.1:18080 {" in rendered
        assert "reverse_proxy 127.0.0.1:18000" in rendered
        assert f"max_size {MAX_REPORT_BYTES // 1024}KiB" in rendered
