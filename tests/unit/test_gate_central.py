"""Gate rule G7: central applications run in containers, stations run none (ADR-0058 §2.1).

Enforces the four structural boundaries of ADR-0058 §2.1:

a. Every application in ``central/<name>/`` ships a ``Containerfile``, a
   Quadlet unit ``deploy/<name>/*.container`` whose image is built from that
   ``Containerfile``, and no systemd ``*.service`` unit in the repository
   starts it.
b. No unit, installer, or image input of a station starts or requires a
   container engine (``deploy/native/**``, ``deploy/slot/**``,
   ``deploy/image/**``, ``deploy/wifi-watchdog/**``,
   ``deploy/network-helper/**``). Conversion code that recognises or removes
   the legacy container stand of a migrated station is listed explicitly in
   :data:`STATION_CONVERSION_ENGINE_ALLOWLIST`, which may only shrink.
c. The packages ``scripts/build_venv.py`` excludes from a station release
   contain every Python distribution under ``central/``, derived dynamically
   from the ``central/`` directory rather than kept by hand.
d. ``services/`` holds no central application: every folder with a Python
   package there is either in a station release (``STATION_PACKAGES``) or in
   :data:`SERVICES_NOT_IN_STATION_RELEASE` with its reason (today: ``weather``).
"""

from __future__ import annotations

import ast
import io
import os
import re
import sys
import tokenize
import tomllib
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import build_venv  # noqa: E402

#: Station deployment trees that must not start or require a container engine.
STATION_DEPLOY_DIRS: tuple[str, ...] = (
    "deploy/native",
    "deploy/slot",
    "deploy/image",
    "deploy/wifi-watchdog",
    "deploy/network-helper",
)


@dataclass(frozen=True)
class ConversionScopeAllowance:
    """One permitted legacy-conversion scope inside a station migration file.

    ``max_lines`` is a ratchet (may only fall); container-starting commands
    such as ``podman run`` are forbidden even inside an allowed scope.
    """

    max_lines: int
    reason: str


#: Per-scope allowances in :data:`STATION_DEPLOY_DIRS` permitted to reference
#: Podman strictly to recognise, stop, remove, or roll back the legacy Stage 1
#: container stand on a converted station.  Never whole-file; every entry is
#: ratcheted by scope and line count.
STATION_CONVERSION_ENGINE_ALLOWLIST: dict[str, dict[str, ConversionScopeAllowance]] = {
    "deploy/native/install.py": {
        "_check_no_running_containers": ConversionScopeAllowance(
            max_lines=6,
            reason="checks for residual Stage 1 Podman runtime directories before Stage 2 install",
        ),
        "build_parser": ConversionScopeAllowance(
            max_lines=1,
            reason="CLI help text for --legacy-containers-stopped conversion attestation",
        ),
    },
    "deploy/native/migrate_station.py": {
        "<module>": ConversionScopeAllowance(
            max_lines=3,
            reason="legacy Podman port-forwarder process names and allowed read/stop argv tokens",
        ),
        "_build_rollback_plan": ConversionScopeAllowance(
            max_lines=1,
            reason=(
                "rollback plan text for verifying Stage 1 Podman images before rollback "
                "re-enables and starts the old container stand "
                "(systemctl --user enable --now silvasonic.service)"
            ),
        ),
        "_check_listening_conflicts": ConversionScopeAllowance(
            max_lines=1,
            reason="recognises Stage 1 Podman port-forwarder listeners on the gateway port",
        ),
        "_check_rollback_stage1_stack_ready": ConversionScopeAllowance(
            max_lines=10,
            reason=(
                "verifies Stage 1 Podman images exist before rollback re-enables and starts "
                "the old container stand (systemctl --user enable --now silvasonic.service)"
            ),
        ),
        "_derive_compose_stage1_images": ConversionScopeAllowance(
            max_lines=1,
            reason="reads image refs from legacy compose.yml during migration/rollback planning",
        ),
        "_discover_stage1_images": ConversionScopeAllowance(
            max_lines=1,
            reason="discovers Stage 1 image refs during conversion preflight",
        ),
        "_evaluate_check": ConversionScopeAllowance(
            max_lines=2,
            reason="warns when Stage 1 Podman image store is empty for rollback readiness",
        ),
        "_get_old_gateway_ports": ConversionScopeAllowance(
            max_lines=2,
            reason="inspects running Stage 1 container ports with read-only `podman ps`",
        ),
        "_normalize_image_variants": ConversionScopeAllowance(
            max_lines=4,
            reason="normalizes short/docker.io/library Stage 1 image refs for store comparison",
        ),
        "_query_local_stage1_store_images": ConversionScopeAllowance(
            max_lines=3,
            reason="lists local Stage 1 images with read-only `podman images`",
        ),
        "_query_stage1_images": ConversionScopeAllowance(
            max_lines=3,
            reason="lists Stage 1 container images with read-only `podman ps -a`",
        ),
        "_run_user_session": ConversionScopeAllowance(
            max_lines=1,
            reason="docstring describing user-session helper for systemctl --user / podman",
        ),
        "_step_stop_containers": ConversionScopeAllowance(
            max_lines=7,
            reason="stops running Stage 1 containers (`podman ps` / `podman stop`) on migration",
        ),
    },
}

#: Folders under ``services/`` with a ``pyproject.toml`` that are not yet part
#: of ``build_venv.STATION_PACKAGES``, each with its reason.  May only shrink as
#: planned station services join the release.
SERVICES_NOT_IN_STATION_RELEASE: dict[str, str] = {
    "weather": (
        "planned station environmental fetcher; joins STATION_PACKAGES with the "
        "package that ships its fetch job (ADR-0053)"
    ),
}

_CONTAINER_ENGINE_RE = re.compile(
    r"(?:(?<![A-Za-z])(?:"
    r"podman(?:-compose)?|docker(?:-compose)?|containerd|buildah|crun|runc|"
    r"conmon|quadlet|moby-engine|nerdctl|systemd-nspawn"
    r")(?![A-Za-z])|docker\.io/)",
    re.IGNORECASE,
)
# Container-starting invocations forbidden even inside an allowlisted conversion scope.
_CONTAINER_START_RE = re.compile(
    r"""(?<![A-Za-z])(?:podman|docker|nerdctl)(?:-compose)?(?![A-Za-z])"""
    r"""[\s"',\[\]()=]+(?:run|start|create|up|exec)(?![A-Za-z])""",
    re.IGNORECASE,
)
_SKIPPED_DIR_NAMES = frozenset({"__pycache__", ".venv", ".tmp", "node_modules", ".git", "target"})
_SKIPPED_SUFFIXES = frozenset({".md", ".gpg", ".pem"})
_SERVICE_DEPENDENCY_KEYS = frozenset(
    {
        "Wants",
        "Requires",
        "BindsTo",
        "Requisite",
        "PartOf",
        "Upholds",
        "OnFailure",
        "OnSuccess",
        "Unit",
        "Service",
    }
)
_SYSTEMD_UNIT_SUFFIXES: tuple[str, ...] = (".service", ".target", ".timer", ".socket", ".path")
_SYSTEMD_DROPIN_SUFFIXES: tuple[str, ...] = tuple(f"{s}.d" for s in _SYSTEMD_UNIT_SUFFIXES)


def _app_dirs(parent: Path) -> list[Path]:
    if not parent.is_dir():
        return []
    return sorted(
        entry
        for entry in parent.iterdir()
        if (
            entry.is_dir()
            and not entry.name.startswith(".")
            and entry.name not in _SKIPPED_DIR_NAMES
        )
    )


def _normalize_image_repo(image_ref: str) -> str:
    """Return the lowercased image repository basename without registry, namespace, or tag."""
    without_digest = image_ref.strip().split("@", 1)[0]
    last_segment = without_digest.rsplit("/", 1)[-1]
    repo_name = last_segment.split(":", 1)[0]
    return repo_name.lower()


def _quadlet_images(quadlet_path: Path) -> list[str]:
    """Return all ``Image=`` values in the ``[Container]`` section of a Quadlet file."""
    images: list[str] = []
    in_container = False
    for raw_line in quadlet_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_container = line == "[Container]"
            continue
        if in_container and "=" in line:
            key, value = line.split("=", 1)
            if key.strip() == "Image" and value.strip():
                images.append(value.strip())
    return images


def _canonical_app_token(value: str) -> str:
    return re.sub(r"[-_]+", "-", value.strip().lower())


def _build_sources_for_app(root: Path, app_name: str) -> list[Path]:
    """Candidate build files that may link ``central/<app>/Containerfile`` to an image name."""
    candidates: list[Path] = []
    build_py = root / "scripts" / "build.py"
    if build_py.is_file():
        candidates.append(build_py)
    workflows_dir = root / ".github" / "workflows"
    if workflows_dir.is_dir():
        candidates.extend(sorted(workflows_dir.glob("*.yml")))
        candidates.extend(sorted(workflows_dir.glob("*.yaml")))
    deploy_compose = root / "deploy" / app_name / "compose.yml"
    if deploy_compose.is_file():
        candidates.append(deploy_compose)
    return candidates


def _image_is_built_from_containerfile(root: Path, app_name: str, image_ref: str) -> bool:
    """Return True when ``image_ref`` belongs to ``app_name`` and builds its Containerfile."""
    expected_repo = _canonical_app_token(f"silvasonic-{app_name}")
    actual_repo = _canonical_app_token(_normalize_image_repo(image_ref))
    if actual_repo != expected_repo:
        return False

    containerfile_rel = f"central/{app_name}/Containerfile"
    image_repo_variants = {
        _normalize_image_repo(image_ref),
        f"silvasonic-{app_name}",
        f"silvasonic_{app_name}",
    }
    for source in _build_sources_for_app(root, app_name):
        text = source.read_text(encoding="utf-8")
        if containerfile_rel not in text:
            continue
        if image_ref in text or any(variant in text for variant in image_repo_variants):
            return True
    return False


def _central_app_identifiers(app_dir: Path) -> tuple[set[str], set[str], set[str], set[str]]:
    """Return ``(unit_names, python_modules, console_scripts, image_names)`` for one central app."""
    name = app_dir.name
    unit_names = {
        f"silvasonic-{name}.service",
        f"silvasonic-{name}@.service",
        f"{name}.service",
        f"{name}@.service",
    }
    python_modules: set[str] = {f"silvasonic.{name.replace('-', '_')}"}
    console_scripts: set[str] = {f"silvasonic-{name}"}
    image_names: set[str] = {
        f"silvasonic-{name}",
        f"silvasonic_{name.replace('-', '_')}",
    }

    src_pkg_root = app_dir / "src" / "silvasonic"
    if src_pkg_root.is_dir():
        for child in src_pkg_root.iterdir():
            if child.is_dir() and not child.name.startswith(".") and child.name != "__pycache__":
                python_modules.add(f"silvasonic.{child.name}")
                image_names.add(f"silvasonic_{child.name}")

    pyproject = app_dir / "pyproject.toml"
    if pyproject.is_file():
        with pyproject.open("rb") as handle:
            data = tomllib.load(handle)
        project = data.get("project", {})
        dist_name = project.get("name")
        if isinstance(dist_name, str) and dist_name.strip():
            clean_dist = dist_name.strip()
            console_scripts.add(clean_dist)
            image_names.add(clean_dist)
            image_names.add(clean_dist.replace("-", "_"))
            unit_names.add(f"{clean_dist}.service")
            unit_names.add(f"{clean_dist}@.service")
        scripts = project.get("scripts", {})
        if isinstance(scripts, dict):
            console_scripts.update(str(script) for script in scripts)

    return unit_names, python_modules, console_scripts, image_names


def _systemd_logical_lines(text: str) -> list[str]:
    """Join systemd backslash line continuations and strip comments/blank lines."""
    joined = re.sub(r"\\\r?\n", " ", text)
    lines: list[str] = []
    for raw_line in joined.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        lines.append(line)
    return lines


def _service_starts_app(
    service_path: Path,
    unit_names: set[str],
    python_modules: set[str],
    console_scripts: set[str],
    image_names: set[str],
) -> bool:
    """Return True if systemd ``*.service`` or drop-in ``*.service.d/*.conf`` starts this app."""
    if service_path.name in unit_names:
        return True
    if service_path.parent.name.endswith(_SYSTEMD_DROPIN_SUFFIXES):
        dropin_unit = service_path.parent.name.removesuffix(".d")
        if dropin_unit in unit_names:
            return True

    text = service_path.read_text(encoding="utf-8")
    for line in _systemd_logical_lines(text):
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        clean_key = key.strip()
        if clean_key in _SERVICE_DEPENDENCY_KEYS:
            referenced_units = set(value.split())
            if referenced_units & unit_names:
                return True
            continue
        if not clean_key.startswith("Exec"):
            continue
        for module in python_modules:
            if re.search(rf"(?<![A-Za-z0-9_.]){re.escape(module)}(?![A-Za-z0-9_])", value):
                return True
        for token in console_scripts | image_names:
            if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(token)}(?![A-Za-z0-9_-])", value):
                return True
    return False


def _iter_systemd_files(root: Path) -> list[Path]:
    """Walk ``root`` pruning ignored dirs and return systemd units and their drop-in ``*.conf``."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIPPED_DIR_NAMES)
        parent = Path(dirpath)
        in_dropin = parent.name.endswith(_SYSTEMD_DROPIN_SUFFIXES)
        for filename in sorted(filenames):
            if filename.endswith(_SYSTEMD_UNIT_SUFFIXES) or (
                in_dropin and filename.endswith(".conf")
            ):
                found.append(parent / filename)
    return found


def central_container_violations(root: Path) -> list[str]:
    """Check ADR-0058 §2.1 rule (a) over ``root`` and return human-readable violations."""
    violations: list[str] = []
    central_root = root / "central"
    apps = _app_dirs(central_root)
    if not apps:
        return ["central/ contains no central applications"]

    all_services = _iter_systemd_files(root)

    for app_dir in apps:
        app_name = app_dir.name
        containerfile = app_dir / "Containerfile"
        if not containerfile.is_file():
            violations.append(f"central/{app_name}: missing Containerfile")

        deploy_dir = root / "deploy" / app_name
        quadlets = sorted(deploy_dir.glob("*.container")) if deploy_dir.is_dir() else []
        if not quadlets:
            violations.append(f"central/{app_name}: missing deploy/{app_name}/*.container Quadlet")
        else:
            matched_built_image = False
            for quadlet in quadlets:
                images = _quadlet_images(quadlet)
                if not images:
                    violations.append(
                        f"{quadlet.relative_to(root).as_posix()}: missing [Container] Image="
                    )
                    continue
                if any(_image_is_built_from_containerfile(root, app_name, img) for img in images):
                    matched_built_image = True
            if not matched_built_image:
                violations.append(
                    f"central/{app_name}: no deploy/{app_name}/*.container Image= is built from "
                    f"central/{app_name}/Containerfile"
                )

        unit_names, python_modules, console_scripts, image_names = _central_app_identifiers(app_dir)
        for service_path in all_services:
            if _service_starts_app(
                service_path, unit_names, python_modules, console_scripts, image_names
            ):
                violations.append(
                    f"{service_path.relative_to(root).as_posix()}: systemd .service starts "
                    f"central application {app_name}"
                )

    return violations


def _is_container_definition_file(path: Path) -> bool:
    """Return True if ``path`` is a container build/unit/compose definition file."""
    lower_name = path.name.lower()
    if path.suffix in {".container", ".kube"}:
        return True
    if lower_name in {"containerfile", "dockerfile"}:
        return True
    if lower_name.startswith(("containerfile.", "dockerfile.")):
        return True
    if lower_name.endswith((".containerfile", ".dockerfile")):
        return True
    return "compose" in lower_name and path.suffix in {".yml", ".yaml"}


def _python_scope_matches(path: Path) -> dict[str, dict[int, str]]:
    """Return ``{enclosing_scope: {lineno: source_line}}`` for engine token matches in ``path``."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    lines = raw.splitlines()
    scopes: list[tuple[int, int, str]] = []
    try:
        tree = ast.parse(raw)
    except SyntaxError:
        tree = None

    if tree is not None:

        def collect(node: ast.AST, prefix: str = "") -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    name = f"{prefix}.{child.name}" if prefix else child.name
                    scopes.append((child.lineno, child.end_lineno or child.lineno, name))
                    collect(child, name)

        collect(tree)

    def scope_of(lineno: int) -> str:
        best = "<module>"
        best_span = 10**9
        for start, end, name in scopes:
            if start <= lineno <= end and (end - start) < best_span:
                best = name
                best_span = end - start
        return best

    hits: dict[str, dict[int, str]] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(raw).readline):
            if tok.type in {
                tokenize.COMMENT,
                tokenize.NL,
                tokenize.NEWLINE,
                tokenize.ENCODING,
                tokenize.ENDMARKER,
            }:
                continue
            if _CONTAINER_ENGINE_RE.search(tok.string):
                lineno = tok.start[0]
                src_line = lines[lineno - 1] if 1 <= lineno <= len(lines) else tok.string
                hits.setdefault(scope_of(lineno), {})[lineno] = src_line
    except tokenize.TokenError:
        for idx, src_line in enumerate(lines, 1):
            if _CONTAINER_ENGINE_RE.search(src_line):
                hits.setdefault("<module>", {})[idx] = src_line
    return hits


def _active_text(path: Path) -> str:
    """Return executable/non-comment text of ``path`` for container-engine scanning."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".py":
        tokens: list[str] = []
        try:
            for tok in tokenize.generate_tokens(io.StringIO(raw).readline):
                if tok.type in {
                    tokenize.COMMENT,
                    tokenize.NL,
                    tokenize.NEWLINE,
                    tokenize.ENCODING,
                    tokenize.ENDMARKER,
                }:
                    continue
                tokens.append(tok.string)
        except tokenize.TokenError:
            return raw
        return " ".join(tokens)
    if path.suffix in {".json", ".lock"}:
        return raw
    return "\n".join(
        line
        for line in raw.splitlines()
        if line.strip() and not line.lstrip().startswith(("#", ";"))
    )


def station_container_engine_violations(
    root: Path,
    allowlist: Mapping[str, Mapping[str, ConversionScopeAllowance]] = (
        STATION_CONVERSION_ENGINE_ALLOWLIST
    ),
) -> tuple[list[str], list[str]]:
    """Check ADR-0058 §2.1 rule (b) over ``root``.

    Returns ``(violations, stale_allowlist_entries)``.
    """
    violations: list[str] = []
    matched_scopes: set[tuple[str, str]] = set()

    for rel_dir in STATION_DEPLOY_DIRS:
        base = root / rel_dir
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or _SKIPPED_DIR_NAMES.intersection(path.relative_to(root).parts):
                continue
            rel = path.relative_to(root).as_posix()
            if _is_container_definition_file(path):
                violations.append(f"{rel}: container definition in station deployment tree")
                continue
            if path.suffix in _SKIPPED_SUFFIXES:
                continue

            if rel in allowlist and path.suffix == ".py":
                file_allow = allowlist[rel]
                scope_hits = _python_scope_matches(path)
                for scope, line_map in sorted(scope_hits.items()):
                    for lineno, src_line in sorted(line_map.items()):
                        if _CONTAINER_START_RE.search(src_line):
                            violations.append(
                                f"{rel}:{lineno} ({scope}): starts a container "
                                f"({src_line.strip()!r})"
                            )
                    allowance = file_allow.get(scope)
                    if allowance is None:
                        first_line = min(line_map)
                        violations.append(
                            f"{rel}:{first_line} ({scope}): references container engine "
                            "outside STATION_CONVERSION_ENGINE_ALLOWLIST"
                        )
                    else:
                        matched_scopes.add((rel, scope))
                        if len(line_map) > allowance.max_lines:
                            violations.append(
                                f"{rel} ({scope}): {len(line_map)} lines reference container "
                                f"engine (allowed max_lines={allowance.max_lines})"
                            )
                continue

            active = _active_text(path)
            match = _CONTAINER_ENGINE_RE.search(active)
            if match is None:
                continue
            violations.append(f"{rel}: references container engine {match.group(0)!r}")

    stale = sorted(
        f"{rel}:{scope}"
        for rel, scopes in allowlist.items()
        for scope in scopes
        if (rel, scope) not in matched_scopes
    )
    return violations, stale


def central_distributions(root: Path) -> set[str]:
    """Read every ``[project].name`` declared under ``root/central/*/pyproject.toml``."""
    names: set[str] = set()
    central_root = root / "central"
    if not central_root.is_dir():
        return names
    for pyproject in sorted(central_root.glob("*/pyproject.toml")):
        with pyproject.open("rb") as handle:
            data = tomllib.load(handle)
        name = data.get("project", {}).get("name")
        if isinstance(name, str) and name.strip():
            names.add(name.strip())
    return names


def central_exclusion_violations(
    root: Path,
    excluded: Collection[str],
    station: Collection[str],
) -> list[str]:
    """Check ADR-0058 §2.1 rule (c): every ``central/`` distribution is excluded from stations."""
    violations: list[str] = []
    central_dists = central_distributions(root)
    if not central_dists:
        return ["central/ contains no Python distribution"]
    excluded_set = set(excluded)
    station_set = set(station)
    for dist in sorted(central_dists):
        if dist not in excluded_set:
            violations.append(f"{dist}: central distribution missing from station exclusions")
        if dist in station_set:
            violations.append(f"{dist}: central distribution listed in STATION_PACKAGES")
    return violations


def services_central_violations(
    root: Path,
    station_packages: Collection[str],
    allowed_non_station: Mapping[str, str] = SERVICES_NOT_IN_STATION_RELEASE,
) -> tuple[list[str], list[str]]:
    """Check ADR-0058 §2.1 rule (d): every Python package in ``services/`` is station or listed.

    Returns ``(violations, stale_allowlist_entries)``.
    """
    violations: list[str] = []
    station_set = set(station_packages)
    used_exceptions: set[str] = set()

    for svc_dir in _app_dirs(root / "services"):
        pyproject = svc_dir / "pyproject.toml"
        if not pyproject.is_file():
            continue
        with pyproject.open("rb") as handle:
            data = tomllib.load(handle)
        dist = data.get("project", {}).get("name")
        if not isinstance(dist, str) or not dist.strip():
            violations.append(f"services/{svc_dir.name}/pyproject.toml: missing [project].name")
            continue
        dist = dist.strip()
        if dist in station_set:
            continue
        if svc_dir.name in allowed_non_station:
            used_exceptions.add(svc_dir.name)
        else:
            violations.append(
                f"services/{svc_dir.name} ({dist}): Python package not in STATION_PACKAGES "
                "and not in SERVICES_NOT_IN_STATION_RELEASE"
            )

    stale = sorted(set(allowed_non_station) - used_exceptions)
    return violations, stale


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _make_valid_central_tree(root: Path, app: str = "atlas") -> None:
    """Create a minimal valid central application tree for seeded-violation tests."""
    _write(root, f"central/{app}/Containerfile", "FROM python:3.14-slim-trixie\n")
    _write(
        root,
        f"central/{app}/pyproject.toml",
        f'[project]\nname = "silvasonic-{app}"\nversion = "0.1.0"\n',
    )
    _write(
        root,
        f"deploy/{app}/silvasonic-{app}.container",
        f"[Container]\nImage=localhost/silvasonic_{app}:latest\n",
    )
    _write(
        root,
        f"deploy/{app}/compose.yml",
        f"# podman build -t localhost/silvasonic_{app}:latest -f central/{app}/Containerfile .\n"
        f"services:\n  {app}:\n    image: localhost/silvasonic_{app}:latest\n",
    )


@pytest.mark.unit
class TestCentralApplicationsInRepo:
    """ADR-0058 §2.1 holds on the real repository."""

    def test_a_central_apps_ship_containerfile_quadlet_and_no_service_unit(self) -> None:
        violations = central_container_violations(ROOT)
        assert not violations, "\n".join(violations)

    def test_b_station_deploy_trees_require_no_container_engine(self) -> None:
        violations, stale = station_container_engine_violations(ROOT)
        assert not violations, "\n".join(violations)
        assert not stale, (
            "STATION_CONVERSION_ENGINE_ALLOWLIST entries no longer reference a container engine; "
            "strike them:\n" + "\n".join(stale)
        )

    def test_c_build_venv_excludes_every_central_distribution_from_folder(
        self, tmp_path: Path
    ) -> None:
        violations = central_exclusion_violations(
            ROOT,
            excluded=build_venv.EXCLUDED_PACKAGES,
            station=build_venv.STATION_PACKAGES,
        )
        assert not violations, "\n".join(violations)

        # Derive dynamically: adding a new folder under central/ excludes it without editing code.
        _write(
            tmp_path,
            "central/atlas/pyproject.toml",
            '[project]\nname = "silvasonic-atlas"\nversion = "0.1.0"\n',
        )
        derived = build_venv.excluded_packages(tmp_path)
        assert "silvasonic-atlas" in derived
        assert "silvasonic-fleet" not in derived
        assert build_venv.excluded_packages(ROOT) == build_venv.EXCLUDED_PACKAGES

    def test_d_services_holds_no_central_application(self) -> None:
        violations, stale = services_central_violations(
            ROOT,
            station_packages=build_venv.STATION_PACKAGES,
        )
        assert not violations, "\n".join(violations)
        assert not stale, (
            "SERVICES_NOT_IN_STATION_RELEASE entries no longer needed; strike them:\n"
            + "\n".join(stale)
        )


@pytest.mark.unit
class TestSeededViolations:
    """Every rule in ADR-0058 §2.1 catches a seeded violation on a fabricated tree."""

    def test_a_catches_missing_containerfile(self, tmp_path: Path) -> None:
        _make_valid_central_tree(tmp_path)
        assert central_container_violations(tmp_path) == []

        (tmp_path / "central/atlas/Containerfile").unlink()
        found = central_container_violations(tmp_path)
        assert any("missing Containerfile" in msg for msg in found), found

    def test_a_catches_missing_quadlet(self, tmp_path: Path) -> None:
        _make_valid_central_tree(tmp_path)
        (tmp_path / "deploy/atlas/silvasonic-atlas.container").unlink()
        found = central_container_violations(tmp_path)
        assert any("missing deploy/atlas/*.container" in msg for msg in found), found

    def test_a_catches_quadlet_image_not_built_from_containerfile(self, tmp_path: Path) -> None:
        _make_valid_central_tree(tmp_path)
        _write(
            tmp_path,
            "deploy/atlas/silvasonic-atlas.container",
            "[Container]\nImage=docker.io/library/nginx:latest\n",
        )
        found = central_container_violations(tmp_path)
        assert any("not" in msg or "no deploy/atlas/*.container Image=" in msg for msg in found), (
            found
        )

    def test_a_catches_systemd_service_starting_central_app(self, tmp_path: Path) -> None:
        _make_valid_central_tree(tmp_path)
        _write(
            tmp_path,
            "deploy/native/stage2/systemd/silvasonic-extra.service",
            "[Service]\nExecStart=/opt/silvasonic/current/venv/bin/python -m silvasonic.atlas\n",
        )
        found = central_container_violations(tmp_path)
        assert any("systemd .service starts central application atlas" in msg for msg in found), (
            found
        )

    def test_a_catches_l1_continuation_exec_condition_underscore_image_dropin_and_wants(
        self, tmp_path: Path
    ) -> None:
        """R8 L1: catches backslash continuations, ExecCondition, _ image names, drop-ins, Wants."""
        cases = {
            "continuation": (
                "deploy/native/stage2/systemd/a.service",
                "[Service]\nExecStart=/opt/silvasonic/current/venv/bin/python \\\n"
                "  -m silvasonic.atlas\n",
            ),
            "exec_condition": (
                "deploy/native/stage2/systemd/b.service",
                "[Service]\nExecCondition=/usr/bin/silvasonic-atlas --check\n",
            ),
            "underscore_image": (
                "deploy/native/stage2/systemd/c.service",
                "[Service]\nExecStart=/usr/bin/podman run localhost/silvasonic_atlas\n",
            ),
            "dropin": (
                "deploy/native/stage2/systemd/silvasonic-api.service.d/extra.conf",
                "[Service]\nExecStartPost=/usr/bin/silvasonic-atlas\n",
            ),
            "wants": (
                "deploy/native/stage2/systemd/d.service",
                "[Unit]\nWants=silvasonic-atlas.service\n[Service]\nExecStart=/bin/true\n",
            ),
            "requires": (
                "deploy/native/stage2/systemd/e.service",
                "[Unit]\nRequires=silvasonic-atlas.service\n[Service]\nExecStart=/bin/true\n",
            ),
            "binds_to": (
                "deploy/native/stage2/systemd/f.service",
                "[Unit]\nBindsTo=silvasonic-atlas.service\n[Service]\nExecStart=/bin/true\n",
            ),
        }
        for label, (rel, content) in cases.items():
            case_root = tmp_path / label
            _make_valid_central_tree(case_root)
            _write(case_root, rel, content)
            found = central_container_violations(case_root)
            assert any(rel in msg for msg in found), f"{label} missed: {found}"

    def test_a_catches_finding8_target_timer_socket_pulling_central_app(
        self, tmp_path: Path
    ) -> None:
        """Finding 8: catches central apps pulled in by .target, .timer, or .socket units."""
        cases = {
            "target_wants": (
                "deploy/native/stage2/systemd/silvasonic.target",
                "[Unit]\nWants=silvasonic-atlas.service\n",
            ),
            "timer_unit": (
                "deploy/native/stage2/systemd/silvasonic-extra.timer",
                "[Timer]\nOnBootSec=1min\nUnit=silvasonic-atlas.service\n",
            ),
            "socket_service": (
                "deploy/native/stage2/systemd/silvasonic-extra.socket",
                "[Socket]\nListenStream=/run/x.sock\nService=silvasonic-atlas.service\n",
            ),
        }
        for label, (rel, content) in cases.items():
            case_root = tmp_path / label
            _make_valid_central_tree(case_root)
            _write(case_root, rel, content)
            found = central_container_violations(case_root)
            assert any(rel in msg for msg in found), f"{label} missed: {found}"

    def test_a_catches_r3_finding6_path_unit_and_upholds_onfailure_onsuccess(
        self, tmp_path: Path
    ) -> None:
        """Review r3 F6: catches .path units and Upholds=/OnFailure=/OnSuccess= dependencies."""
        cases = {
            "path_unit": (
                "deploy/native/stage2/systemd/silvasonic-extra.path",
                "[Path]\nPathExists=/run/x\nUnit=silvasonic-atlas.service\n",
            ),
            "upholds": (
                "deploy/native/stage2/systemd/u.service",
                "[Unit]\nUpholds=silvasonic-atlas.service\n[Service]\nExecStart=/bin/true\n",
            ),
            "on_failure": (
                "deploy/native/stage2/systemd/f.service",
                "[Unit]\nOnFailure=silvasonic-atlas.service\n[Service]\nExecStart=/bin/true\n",
            ),
            "on_success": (
                "deploy/native/stage2/systemd/s.service",
                "[Unit]\nOnSuccess=silvasonic-atlas.service\n[Service]\nExecStart=/bin/true\n",
            ),
        }
        for label, (rel, content) in cases.items():
            case_root = tmp_path / label
            _make_valid_central_tree(case_root)
            _write(case_root, rel, content)
            found = central_container_violations(case_root)
            assert any(rel in msg for msg in found), f"{label} missed: {found}"

    def test_b_catches_l2_underscored_identifiers_container_files_and_engines(
        self, tmp_path: Path
    ) -> None:
        """R8 L2: catches podman_socket, DOCKER_HOST, Dockerfile, *.Containerfile, *.kube, etc."""
        cases = {
            "podman_socket": ("deploy/native/check.py", "path = '/run/podman_socket'\n"),
            "docker_host": ("deploy/native/env.py", "KEY = 'DOCKER_HOST'\n"),
            "dockerfile": ("deploy/native/Dockerfile", "FROM scratch\n"),
            "containerfile_ext": ("deploy/native/atlas.Containerfile", "FROM scratch\n"),
            "kube_file": ("deploy/native/app.kube", "[Kube]\nYaml=app.yaml\n"),
            "moby_engine": ("deploy/image/packages.txt", "moby-engine\n"),
            "nerdctl": ("deploy/slot/check.sh", "nerdctl ps\n"),
            "systemd_nspawn": ("deploy/native/run.sh", "systemd-nspawn -D /srv\n"),
        }
        for label, (rel, content) in cases.items():
            case_root = tmp_path / label
            _write(case_root, rel, content)
            found, _ = station_container_engine_violations(case_root, allowlist={})
            assert any(rel in msg for msg in found), f"{label} missed: {found}"

    def test_b_catches_m3_podman_run_added_to_exempt_installer_or_migrator(
        self, tmp_path: Path
    ) -> None:
        """R8 M3: appending podman run to install.py or migrate_station.py fails the gate."""
        install_src = (ROOT / "deploy/native/install.py").read_text(encoding="utf-8")
        seed_fn = (
            "\ndef _rogue_start_redis() -> None:\n"
            '    subprocess.run(["podman", "run", "-d", "docker.io/library/redis"], check=True)\n'
        )
        _write(tmp_path, "deploy/native/install.py", install_src + seed_fn)
        found_install, _ = station_container_engine_violations(tmp_path)
        assert any("deploy/native/install.py" in msg for msg in found_install), found_install

        mig_root = tmp_path / "mig"
        mig_src = (ROOT / "deploy/native/migrate_station.py").read_text(encoding="utf-8")
        _write(mig_root, "deploy/native/migrate_station.py", mig_src + seed_fn)
        found_mig, _ = station_container_engine_violations(mig_root)
        assert any("deploy/native/migrate_station.py" in msg for msg in found_mig), found_mig

        # Even inside an already-allowed function, adding `podman run` must fail.
        inside_root = tmp_path / "inside"
        patched = install_src.replace(
            "def _check_no_running_containers(",
            "def _check_no_running_containers(",
            1,
        )
        marker = "if podman_runtime is not None:"
        assert marker in patched
        patched = patched.replace(
            marker,
            'subprocess.run(["podman", "run", "-d", "redis"], check=True)\n    ' + marker,
            1,
        )
        _write(inside_root, "deploy/native/install.py", patched)
        found_inside, _ = station_container_engine_violations(inside_root)
        assert any("starts a container" in msg for msg in found_inside), found_inside

    def test_b_catches_container_engine_in_station_unit_and_image_packages(
        self, tmp_path: Path
    ) -> None:
        _write(
            tmp_path,
            "deploy/native/stage2/systemd/silvasonic-api.service",
            "[Unit]\nRequires=podman.socket\n[Service]\nExecStart=/usr/bin/silvasonic-api\n",
        )
        _write(
            tmp_path,
            "deploy/image/packages.txt",
            "# excluded: podman\nsystemd\npodman\n",
        )
        _write(
            tmp_path,
            "deploy/slot/usr/local/libexec/silvasonic_slot/check.py",
            'CMD = ["docker", "ps"]\n',
        )
        _write(
            tmp_path,
            "deploy/network-helper/silvasonic-network-helper.container",
            "[Container]\nImage=localhost/nh:latest\n",
        )
        violations, stale = station_container_engine_violations(tmp_path, allowlist={})
        assert len(violations) == 4, violations
        assert stale == []

    def test_b_catches_stale_allowlist_entry(self, tmp_path: Path) -> None:
        _write(tmp_path, "deploy/native/install.py", "def main() -> None:\n    pass\n")
        violations, stale = station_container_engine_violations(
            tmp_path,
            allowlist={
                "deploy/native/install.py": {
                    "_check_no_running_containers": ConversionScopeAllowance(
                        max_lines=1, reason="legacy conversion"
                    )
                }
            },
        )
        assert violations == []
        assert stale == ["deploy/native/install.py:_check_no_running_containers"]

    def test_c_catches_unexcluded_central_distribution(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            "central/atlas/pyproject.toml",
            '[project]\nname = "silvasonic-atlas"\nversion = "0.1.0"\n',
        )
        found = central_exclusion_violations(
            tmp_path,
            excluded=("silvasonic-test-utils",),
            station=("silvasonic-atlas",),
        )
        assert any("missing from station exclusions" in msg for msg in found), found
        assert any("listed in STATION_PACKAGES" in msg for msg in found), found

    def test_d_catches_central_package_left_in_services_and_stale_exception(
        self, tmp_path: Path
    ) -> None:
        _write(
            tmp_path,
            "services/atlas/pyproject.toml",
            '[project]\nname = "silvasonic-atlas"\nversion = "0.1.0"\n',
        )
        _write(
            tmp_path,
            "services/api/pyproject.toml",
            '[project]\nname = "silvasonic-api"\nversion = "0.1.0"\n',
        )
        violations, stale = services_central_violations(
            tmp_path,
            station_packages=("silvasonic-api",),
            allowed_non_station={"weather": "planned"},
        )
        assert any("services/atlas (silvasonic-atlas)" in msg for msg in violations), violations
        assert stale == ["weather"]
