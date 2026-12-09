"""The browser of the e2e tests: the pinned Playwright image the Web Gate uses.

``web/scripts/e2e-container.mjs`` pins the image by digest; it is read from
there, so both runs use one image and a new pin reaches both.  The container
joins the stack's network and runs ``web/playwright.stack.config.ts`` against
the gateway; nothing is installed on the host.  ``web/`` is mounted
read-only: ``node_modules`` comes from the Web Gate's ``pnpm install``, and
Playwright writes its results into a directory of the test's own.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from docker.errors import ImageNotFound
from testcontainers.core.container import DockerContainer
from testcontainers.core.docker_client import DockerClient
from testcontainers.core.network import Network

WEB = Path(__file__).resolve().parents[2] / "web"
PINNING_SCRIPT = WEB / "scripts" / "e2e-container.mjs"
CONFIG = "playwright.stack.config.ts"
#: The browser container's memory limit; Chromium with two pages needs well under it.
MEMORY_LIMIT = "2g"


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


def run_playwright(
    network: Network,
    base_url: str,
    credentials: tuple[str, str],
    seeded: dict[str, str],
    results: Path,
    timeout_s: float,
    *,
    session_token: str | None = None,
) -> BrowserRun:
    """Run the stack's specs in the Playwright image on ``network``; wait for its end.

    Args:
        network: The stack's network; the gateway answers there at ``base_url``.
        base_url: The gateway as the browser reaches it.
        credentials: The gateway's test login (``httpCredentials``).
        seeded: The ids the seed wrote, handed to the specs as JSON.
        results: Host directory for Playwright's traces and screenshots.
        timeout_s: How long the run may take before it counts as hung.
        session_token: Optional Station API session cookie secret for the browser.
    """
    user, password = credentials
    results.chmod(0o777)  # container root is the host user under rootless Podman
    browser = (
        DockerContainer(playwright_image())
        .with_kwargs(
            log_config={"type": "k8s-file"},
            mem_limit=MEMORY_LIMIT,
            shm_size="1g",
            # The source tree keeps its SELinux labels; the container reads it unconfined.
            security_opt=["label=disable"],
            working_dir="/work",
        )
        .with_volume_mapping(str(WEB), "/work", "ro")
        .with_volume_mapping(str(results), "/results", "rw")
        .with_env("CI", "1")
        .with_env("SILVASONIC_E2E_BASE_URL", base_url)
        .with_env("SILVASONIC_E2E_USER", user)
        .with_env("SILVASONIC_E2E_PASSWORD", password)
        .with_env("SILVASONIC_E2E_SEED", json.dumps(seeded))
        .with_env("SILVASONIC_E2E_RESULTS", "/results")
        .with_network(network)
        .with_command(["node", "node_modules/@playwright/test/cli.js", "test", "--config", CONFIG])
    )
    if session_token:
        browser = browser.with_env("SILVASONIC_E2E_SESSION_TOKEN", session_token)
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
