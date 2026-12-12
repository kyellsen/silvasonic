"""The browser of the e2e tests: the pinned Playwright image the Web Gate uses.

``web/scripts/e2e-container.mjs`` pins the image by digest; it is read from
there, so both runs use one image and a new pin reaches both.

- ``run_playwright`` joins the stack's network and runs
  ``web/playwright.stack.config.ts`` against the gateway with ``web/`` mounted
  read-only.
- ``run_recorded_playwright`` runs ``web/playwright.config.ts`` (all recorded
  specs, desktop and phone) with ``network_mode="none"`` against ``vite
  preview`` of ``web/build/``, building ``web/build/`` first when missing or
  older than its source inputs.

Nothing is installed on the host: ``node_modules`` comes from the Web Gate's
``pnpm install``, and Playwright writes its results into a directory of the
test's own.
"""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from docker.errors import ImageNotFound
from testcontainers.core.container import DockerContainer
from testcontainers.core.docker_client import DockerClient
from testcontainers.core.network import Network

WEB = Path(__file__).resolve().parents[2] / "web"
PINNING_SCRIPT = WEB / "scripts" / "e2e-container.mjs"
CONFIG = "playwright.stack.config.ts"
RECORDED_CONFIG = "playwright.config.ts"
#: The browser container's memory limit. Four Chromium workers on the recorded
#: specs went past 2 GiB in December 2026: the kernel then killed renderers inside
#: the container, and Playwright reported "Target crashed" for whichever page was
#: open, a different spec in every run. The container's peak was 2.8 GiB with 412
#: specs and 3.4 GiB with 444, so the limit leaves room for the suite to grow.
MEMORY_LIMIT = "6g"
#: Where Homebrew installs ``pnpm``/``node`` when PATH omits it (appended, never prepended).
EXTRA_TOOL_DIRS: tuple[str, ...] = ("/home/linuxbrew/.linuxbrew/bin",)
#: Directories under ``web/`` whose files feed into ``pnpm run build``.
WEB_BUILD_INPUT_DIRS: tuple[str, ...] = ("src", "messages", "static", "vendor", "project.inlang")
#: Top-level files under ``web/`` that feed into ``pnpm run build``.
WEB_BUILD_INPUT_FILES: tuple[str, ...] = (
    "package.json",
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
    "paraglide.config.ts",
    "svelte.config.js",
    "tsconfig.json",
    "vite.config.ts",
)
#: Generated subtrees refreshed by ``pnpm run gate`` without changing sources.
WEB_BUILD_GENERATED_SUBTREES: tuple[Path, ...] = (Path("src") / "lib" / "paraglide",)


def playwright_image() -> str:
    """The image reference ``e2e-container.mjs`` pins, its version filled in."""
    source = PINNING_SCRIPT.read_text(encoding="utf-8")
    version = re.search(r'const VERSION = "([^"]+)";', source)
    image = re.search(r"const IMAGE = `([^`]+)`;", source)
    if version is None or image is None:
        msg = f"{PINNING_SCRIPT}: no VERSION or IMAGE constant to read the pinned image from"
        raise ValueError(msg)
    return image.group(1).replace("${VERSION}", version.group(1))


def missing_prerequisite() -> str | None:
    """What the browser run lacks on this machine, with the command that fixes it.

    Nothing is fetched here: a missing ``node_modules`` or image fails the test
    instead of skipping it (a skip would be a hole in the gate) or pulling
    2.6 GB unasked.  Docker's API would pull a missing image on start, so the
    image is looked up first, in the store the containers start from.
    """
    pinned = playwright_image()
    installed = installed_playwright()
    if installed is None:
        return "web/node_modules is missing; run `pnpm install --frozen-lockfile` in web/"
    version = pinned.split(":v", 1)[1].split("-", 1)[0]
    if installed != version:
        return (
            f"web/node_modules has Playwright {installed}, the pinned image {version}; "
            "run `pnpm install --frozen-lockfile` in web/"
        )
    try:
        DockerClient().client.images.get(pinned)
    except ImageNotFound:
        return f"the pinned Playwright image is missing; run `podman pull {pinned}`"
    return None


def installed_playwright() -> str | None:
    """The ``@playwright/test`` version in ``web/node_modules``; ``None`` before an install."""
    manifest = WEB / "node_modules" / "@playwright" / "test" / "package.json"
    if not manifest.is_file():
        return None
    return str(json.loads(manifest.read_text(encoding="utf-8"))["version"])


@dataclass(frozen=True)
class BrowserRun:
    """How the Playwright run ended."""

    exit_code: int
    output: str


def _partial_container_logs(container: DockerContainer) -> str:
    """Return decoded logs collected so far from ``container``, or empty if unreadable."""
    try:
        raw = container.get_wrapped_container().logs()
    except Exception:
        return ""
    if not isinstance(raw, bytes | bytearray):
        return ""
    return raw.decode(errors="replace").strip()


def run_playwright(
    network: Network | None,
    base_url: str,
    credentials: tuple[str, str],
    seeded: dict[str, str],
    results: Path,
    timeout_s: float,
    *,
    extra_hosts: Mapping[str, str] | None = None,
    network_mode: str | None = None,
) -> BrowserRun:
    """Run the stack's specs in the Playwright image on ``network`` or ``network_mode``.

    Args:
        network: The stack's container network; pass ``None`` when ``network_mode`` is set.
        base_url: The gateway as the browser reaches it.
        credentials: The gateway's test login (``httpCredentials``).
        seeded: The ids the seed wrote, handed to the specs as JSON.
        results: Host directory for Playwright's traces and screenshots.
        timeout_s: How long the run may take before it counts as hung.
        extra_hosts: Optional fixed ``/etc/hosts`` entries (``--add-host``),
            e.g. pinning the gateway alias to its live address on ``network``.
        network_mode: Optional container network mode (e.g. ``"host"`` for native
            loopback stacks); mutually exclusive with ``network``.
    """
    if (network is None) == (network_mode is None):
        msg = "Pass exactly one of network or network_mode to run_playwright"
        raise ValueError(msg)

    user, password = credentials
    results.chmod(0o777)  # container root is the host user under rootless Podman
    kwargs: dict[str, object] = {
        "log_config": {"type": "k8s-file"},
        "mem_limit": MEMORY_LIMIT,
        "shm_size": "1g",
        # The source tree keeps its SELinux labels; the container reads it unconfined.
        "security_opt": ["label=disable"],
        "working_dir": "/work",
    }
    if network_mode is not None:
        kwargs["network_mode"] = network_mode
    if extra_hosts:
        kwargs["extra_hosts"] = dict(extra_hosts)
    browser = (
        DockerContainer(playwright_image())
        .with_kwargs(**kwargs)
        .with_volume_mapping(str(WEB), "/work", "ro")
        .with_volume_mapping(str(results), "/results", "rw")
        .with_env("CI", "1")
        .with_env("SILVASONIC_E2E_BASE_URL", base_url)
        .with_env("SILVASONIC_E2E_USER", user)
        .with_env("SILVASONIC_E2E_PASSWORD", password)
        .with_env("SILVASONIC_E2E_SEED", json.dumps(seeded))
        .with_env("SILVASONIC_E2E_RESULTS", "/results")
    )
    if network is not None:
        browser = browser.with_network(network)
    browser = browser.with_command(
        ["node", "node_modules/@playwright/test/cli.js", "test", "--config", CONFIG]
    )
    browser.start()
    try:
        wrapped = browser.get_wrapped_container()
        ended = wrapped.wait(timeout=timeout_s)
        output = wrapped.logs().decode(errors="replace")
        return BrowserRun(exit_code=int(ended["StatusCode"]), output=output)
    except Exception as exc:
        partial = _partial_container_logs(browser)
        if partial:
            msg = f"Playwright wait failed ({type(exc).__name__}: {exc})\n{partial}"
            raise RuntimeError(msg) from exc
        raise
    finally:
        browser.stop()


def _find_tool(name: str) -> str | None:
    """Locate ``name`` on PATH first, then in ``EXTRA_TOOL_DIRS`` without mutating PATH."""
    return shutil.which(name) or shutil.which(name, path=os.pathsep.join(EXTRA_TOOL_DIRS))


def _is_build_fresh(web_dir: Path) -> bool:
    """Return True iff ``web/build/index.html`` exists and is no older than build inputs."""
    index = web_dir / "build" / "index.html"
    if not index.is_file():
        return False
    build_mtime_ns = index.stat().st_mtime_ns

    for rel in WEB_BUILD_INPUT_FILES:
        candidate = web_dir / rel
        if candidate.is_file() and candidate.stat().st_mtime_ns > build_mtime_ns:
            return False

    generated_roots = {web_dir / subtree for subtree in WEB_BUILD_GENERATED_SUBTREES}
    for rel_dir in WEB_BUILD_INPUT_DIRS:
        root = web_dir / rel_dir
        if not root.is_dir():
            continue
        for current, dirnames, filenames in os.walk(root):
            current_path = Path(current)
            dirnames[:] = [d for d in dirnames if (current_path / d) not in generated_roots]
            if current_path.stat().st_mtime_ns > build_mtime_ns:
                return False
            for name in filenames:
                if (current_path / name).stat().st_mtime_ns > build_mtime_ns:
                    return False

    return True


def ensure_web_build(web_dir: Path = WEB) -> None:
    """Build ``web/build/`` when missing or older than the app's source inputs.

    Uses ``pnpm run build`` with ``web_dir``'s already-installed ``node_modules``
    (offline, no install step). Fails loudly when ``pnpm`` is missing or the
    build fails.
    """
    if _is_build_fresh(web_dir):
        return
    pnpm = _find_tool("pnpm")
    if pnpm is None:
        msg = "pnpm not found on PATH; cannot build web/build/ for recorded e2e specs"
        raise RuntimeError(msg)
    env = dict(os.environ)
    tool_dir = str(Path(pnpm).parent)
    path_parts = env.get("PATH", "").split(os.pathsep) if env.get("PATH") else []
    if tool_dir not in path_parts:
        env["PATH"] = os.pathsep.join([*path_parts, tool_dir]) if path_parts else tool_dir
    built = subprocess.run(
        [pnpm, "run", "build"],
        cwd=web_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if built.returncode != 0:
        output = f"{built.stdout}{built.stderr}".strip()
        msg = f"pnpm run build failed (exit {built.returncode}):\n{output}"
        raise RuntimeError(msg)
    if not (web_dir / "build" / "index.html").is_file():
        msg = f"pnpm run build succeeded, but {web_dir / 'build' / 'index.html'} is still missing"
        raise RuntimeError(msg)


def run_recorded_playwright(
    results: Path,
    timeout_s: float,
    *,
    web_dir: Path = WEB,
) -> BrowserRun:
    """Run all recorded specs (``web/playwright.config.ts``) in the Playwright image, offline.

    ``vite preview`` serves ``web/build/`` on ``127.0.0.1`` inside a networkless
    container (``network_mode="none"``). ``web_dir`` is mounted read-write so
    Vite can write and unlink its transient ``node_modules/.vite-temp`` config
    bundle (matching ``web/scripts/e2e-container.mjs``), while Playwright writes
    failure traces and screenshots into ``results`` via ``SILVASONIC_E2E_RESULTS``.

    Args:
        results: Host directory for Playwright's traces and screenshots.
        timeout_s: How long the run may take before it counts as hung.
        web_dir: Path to ``web/`` (overridden in unit tests).
    """
    results.chmod(0o777)  # container root is the host user under rootless Podman
    browser = (
        DockerContainer(playwright_image())
        .with_kwargs(
            log_config={"type": "k8s-file"},
            mem_limit=MEMORY_LIMIT,
            shm_size="1g",
            network_mode="none",
            # The source tree keeps its SELinux labels; the container reads it unconfined.
            security_opt=["label=disable"],
            working_dir="/work",
        )
        .with_volume_mapping(str(web_dir), "/work", "rw")
        .with_volume_mapping(str(results), "/results", "rw")
        .with_env("CI", "1")
        .with_env("SILVASONIC_E2E_RESULTS", "/results")
        .with_command(
            ["node", "node_modules/@playwright/test/cli.js", "test", "--config", RECORDED_CONFIG]
        )
    )
    browser.start()
    try:
        wrapped = browser.get_wrapped_container()
        ended = wrapped.wait(timeout=timeout_s)
        output = wrapped.logs().decode(errors="replace")
        return BrowserRun(exit_code=int(ended["StatusCode"]), output=output)
    finally:
        browser.stop()


if __name__ == "__main__":
    # The CI job pulls the image this prints, so the pin has one place.
    print(playwright_image())
