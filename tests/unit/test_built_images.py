"""Unit tests for the build ID that ties the system and smoke stages to this run's images.

``just ci`` labels every image it builds with a build ID of its own; the
system and smoke stages fail when an image they would start carries another
(2026-12-06: two gate runs tested an older build under the same name).
"""

from __future__ import annotations

import os
import subprocess
import warnings
from pathlib import Path
from unittest.mock import patch

import build
import ci
import pytest
import yaml
from silvasonic.test_utils import built_images
from silvasonic.test_utils.built_images import (
    BUILD_ID_VAR,
    BUILD_LABEL,
    BUILT_SERVICES_VAR,
    check_built_images,
    image_of,
)

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _no_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """No build ID; what a test sets, even through os.environ, is undone after it."""
    for var in (BUILD_ID_VAR, BUILT_SERVICES_VAR):
        monkeypatch.setenv(var, "")
        monkeypatch.delenv(var)


def _shown(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


@pytest.mark.unit
class TestCheckBuiltImages:
    """In `just ci` a stale image fails the stage; without a build it warns."""

    def test_the_images_of_this_build_pass(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(BUILD_ID_VAR, "run-1")
        monkeypatch.setenv(BUILT_SERVICES_VAR, "controller,birdnet")
        with patch.object(built_images, "build_label", return_value="run-1") as label:
            check_built_images("System tests")
        assert [c.args[0] for c in label.call_args_list] == [
            image_of("controller"),
            image_of("birdnet"),
        ]

    def test_an_image_of_another_build_fails_the_stage(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(BUILD_ID_VAR, "run-2")
        monkeypatch.setenv(BUILT_SERVICES_VAR, "controller,birdnet")
        labels = {image_of("controller"): "run-2", image_of("birdnet"): "run-1"}
        with (
            patch.object(built_images, "build_label", side_effect=labels.get),
            pytest.raises(pytest.fail.Exception) as failed,
        ):
            check_built_images("System tests")
        assert "localhost/silvasonic_birdnet:latest: build run-1" in str(failed.value)
        assert "silvasonic_controller" not in str(failed.value)

    @pytest.mark.parametrize(("label", "found"), [(None, "missing"), ("", "build (none)")])
    def test_a_missing_or_unlabelled_image_fails_the_stage(
        self, monkeypatch: pytest.MonkeyPatch, label: str | None, found: str
    ) -> None:
        monkeypatch.setenv(BUILD_ID_VAR, "run-3")
        monkeypatch.setenv(BUILT_SERVICES_VAR, "bats")
        with (
            patch.object(built_images, "build_label", return_value=label),
            pytest.raises(pytest.fail.Exception) as failed,
        ):
            check_built_images("Smoke tests")
        assert f"silvasonic_bats:latest: {found}" in str(failed.value)

    def test_a_build_without_its_services_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(BUILD_ID_VAR, "run-4")
        with pytest.raises(pytest.fail.Exception):
            check_built_images("System tests")

    def test_without_a_build_it_warns_with_the_ages(self) -> None:
        ages = ["localhost/silvasonic_api:latest, 3 hours ago"]
        with (
            patch.object(built_images, "image_ages", return_value=ages),
            patch.object(built_images, "build_label") as label,
            warnings.catch_warnings(record=True) as caught,
        ):
            warnings.simplefilter("always")
            check_built_images("System tests")
        assert len(caught) == 1
        assert "3 hours ago" in str(caught[0].message)
        assert BUILD_ID_VAR in str(caught[0].message)
        label.assert_not_called()


@pytest.mark.unit
class TestBuildLabel:
    @pytest.mark.parametrize(
        ("shown", "label"),
        [(_shown("run-5\n"), "run-5"), (_shown("<no value>\n"), ""), (_shown("", 125), None)],
        ids=["labelled", "unlabelled", "missing"],
    )
    def test_reads_the_label(
        self, shown: subprocess.CompletedProcess[str], label: str | None
    ) -> None:
        with patch("silvasonic.test_utils.built_images.subprocess.run", return_value=shown) as run:
            assert built_images.build_label(image_of("api")) == label
        assert BUILD_LABEL in " ".join(run.call_args.args[0])


@pytest.mark.unit
class TestTheRunLabelsItsImages:
    def test_every_built_service_carries_the_build_id(self) -> None:
        compose = yaml.safe_load((_ROOT / "compose.yml").read_text(encoding="utf-8"))
        built = {name: svc for name, svc in compose["services"].items() if "build" in svc}
        assert built
        for name, service in built.items():
            assert service["build"].get("labels") == {BUILD_LABEL: f"${{{BUILD_ID_VAR}:-}}"}, name

    def test_scripts_and_tests_use_the_same_names(self) -> None:
        assert (build.BUILD_ID_VAR, build.BUILT_SERVICES_VAR, build.BUILD_LABEL) == (
            BUILD_ID_VAR,
            BUILT_SERVICES_VAR,
            BUILD_LABEL,
        )

    def test_ci_gives_each_build_a_new_id(self) -> None:
        seen: list[str] = []
        with patch.object(build, "main", side_effect=lambda: seen.append(os.environ[BUILD_ID_VAR])):
            ci._stage_build()
            ci._stage_build()
        assert len(set(seen)) == 2
        assert all(seen)

    @pytest.mark.parametrize("with_id", [True, False])
    def test_build_names_what_it_built_only_for_a_run(
        self, monkeypatch: pytest.MonkeyPatch, with_id: bool
    ) -> None:
        if with_id:
            monkeypatch.setenv(BUILD_ID_VAR, "run-6")
        monkeypatch.setattr("sys.argv", ["build.py"])
        with (
            patch.object(build, "ensure_initialized"),
            patch.object(build, "services_to_build", return_value=["controller", "bats"]),
            patch.object(build, "compose", return_value=0),
            patch.object(build, "_check_dangling_images"),
        ):
            build.main()
        expected = "controller,bats" if with_id else None
        assert os.environ.get(BUILT_SERVICES_VAR) == expected
