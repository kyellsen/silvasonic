"""Do the system and smoke tests start the images this run built?

They start images by name, ``localhost/silvasonic_<service>:latest``. On
2026-12-06 two gate runs built their images under another name and the
tests checked an older build, green, without a word. ``just ci`` therefore
labels every image it builds with a build ID of its own (``scripts/ci.py``,
``scripts/build.py``, ``compose.yml``), and the system and smoke stages check
the label before the first test:

- With ``SILVASONIC_BUILD_ID`` set, an image named in
  ``SILVASONIC_BUILT_SERVICES`` that is missing or carries another ID fails
  the stage.
- Without it (``just test-system`` after a build of its own, or none) the
  stage warns and says how old the images are.

Each test's own image guard (``require_image``) skips an image of another
build inside ``just ci``, so an image the build skipped is never tested stale.
"""

import os
import subprocess
import warnings

import pytest

# The same names as in scripts/build.py, which cannot import this package.
BUILD_ID_VAR = "SILVASONIC_BUILD_ID"
BUILT_SERVICES_VAR = "SILVASONIC_BUILT_SERVICES"
BUILD_LABEL = "org.silvasonic.build"
PROJECT = "silvasonic"


def image_of(service: str) -> str:
    """The image the tests start for a compose service."""
    return f"localhost/{PROJECT}_{service}:latest"


def build_label(image: str) -> str | None:
    """The image's build ID label: ``""`` if it has none, ``None`` if there is no image."""
    try:
        shown = subprocess.run(
            [
                "podman",
                "image",
                "inspect",
                "--format",
                f'{{{{index .Labels "{BUILD_LABEL}"}}}}',
                image,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if shown.returncode != 0:
        return None
    label = shown.stdout.strip()
    return "" if label == "<no value>" else label


def require_image(image: str) -> None:
    """Skip the test unless ``image`` exists and, inside ``just ci``, is this run's build.

    The session check covers the images the build made. A test can also start
    one the build skipped (for example, an optional profile service when it is
    off): inside ``just ci`` such an image counts as not built, and the skip
    says so.
    """
    label = build_label(image)
    if label is None:
        pytest.skip(f"Image '{image}' not found — run 'just build' first")
    build_id = os.environ.get(BUILD_ID_VAR, "").strip()
    if build_id and label != build_id:
        pytest.skip(
            f"Image '{image}' is from another build ({label or 'no build ID'}), "
            f"not from this run's {build_id}"
        )


def stale_images(build_id: str, services: list[str]) -> list[str]:
    """The images of ``services`` that this build did not make, with what they are instead."""
    stale = []
    for service in services:
        image = image_of(service)
        label = build_label(image)
        if label != build_id:
            found = "missing" if label is None else f"build {label or '(none)'}"
            stale.append(f"{image}: {found}")
    return stale


def image_ages() -> list[str]:
    """Each project image with its age, e.g. ``localhost/silvasonic_api:latest, 3 hours ago``."""
    try:
        listed = subprocess.run(
            [
                "podman",
                "images",
                "--filter",
                f"reference=localhost/{PROJECT}_*",
                "--format",
                "{{.Repository}}:{{.Tag}}, {{.CreatedSince}}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    if listed.returncode != 0:
        return []
    return sorted(line for line in listed.stdout.splitlines() if line.strip())


def check_built_images(stage: str) -> None:
    """Fail ``stage`` if it would start images this run did not build; warn without a run.

    Args:
        stage: The stage's name for the message, e.g. ``System tests``.
    """
    build_id = os.environ.get(BUILD_ID_VAR, "").strip()
    if not build_id:
        ages = "; ".join(image_ages()) or "none found"
        warnings.warn(
            f"{stage} start images that no build of this run made "
            f"({BUILD_ID_VAR} is unset): {ages}",
            UserWarning,
            stacklevel=2,
        )
        return

    services = [s.strip() for s in os.environ.get(BUILT_SERVICES_VAR, "").split(",") if s.strip()]
    if not services:
        pytest.fail(
            f"{BUILD_ID_VAR} is set, but {BUILT_SERVICES_VAR} names no image", pytrace=False
        )
    stale = stale_images(build_id, services)
    if stale:
        pytest.fail(
            f"{stage} would start images that build {build_id} did not make: " + "; ".join(stale),
            pytrace=False,
        )
