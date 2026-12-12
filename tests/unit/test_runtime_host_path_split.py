"""The runtime directory in the Controller's container and on the host (ADR-0041 §5).

The Controller runs in a container and makes each Tier 2 container's runtime
subdirectory in its own view of the directory, while Podman resolves the
mount's source on the host.  A wrong split would send every Recorder down
the start without its runtime mount, silently.  These tests hold the split
(``RuntimePaths``) to the values ``compose.yml`` and the station's playbook
give it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from compose import RUNTIME_VAR, runtime_path
from silvasonic.controller.container_spec import (
    RuntimePaths,
    Tier2ServiceSpec,
    runtime_labels,
    runtime_status_mount,
)

ROOT = Path(__file__).resolve().parents[2]
#: The station's runtime directory: the playbook's user unit runs `just
#: start` under systemd's user manager, whose XDG_RUNTIME_DIR is
#: /run/user/<uid>; the first user of Raspberry Pi OS has uid 1000.
STATION_HOST = "/run/user/1000/silvasonic"
HARDWARE_ID = "0869-0389-00000000034F"


def _controller() -> dict[str, object]:
    services = yaml.safe_load((ROOT / "compose.yml").read_text(encoding="utf-8"))["services"]
    return services["controller"]


@pytest.mark.unit
class TestComposeGivesTheSplit:
    """compose.yml hands the Controller both views of one directory."""

    def test_the_controller_sees_the_host_directory_at_its_runtime_path(self) -> None:
        """RUNTIME_PATH is the container side of the mount, RUNTIME_HOST_PATH its host side."""
        controller = _controller()
        environment = controller["environment"]
        assert isinstance(environment, dict)
        volumes = controller["volumes"]
        assert isinstance(volumes, list)
        mounts = [str(v).split(":") for v in volumes if str(v).split(":")[1] == "/run/silvasonic"]
        assert mounts == [["${SILVASONIC_RUNTIME_PATH}", "/run/silvasonic", "z"]]
        assert environment["SILVASONIC_RUNTIME_PATH"] == "/run/silvasonic"
        assert environment["SILVASONIC_RUNTIME_HOST_PATH"] == "${SILVASONIC_RUNTIME_PATH}"

    def test_the_station_host_directory_matches_native_recorder_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """station.yml sets SILVASONIC_RUNTIME_PATH=/run/silvasonic (matching compose.py)."""
        play = yaml.safe_load((ROOT / "deploy/prototype/station.yml").read_text(encoding="utf-8"))[
            0
        ]
        assert play["vars"]["silvasonic_runtime_path"] == "/run/silvasonic"
        assert play["vars"]["silvasonic_env"][RUNTIME_VAR] == "{{ silvasonic_runtime_path }}"
        assert re.fullmatch(
            r"/run/user/\{\{.*user_uid.*\}\}", play["environment"]["XDG_RUNTIME_DIR"]
        )
        monkeypatch.delenv(RUNTIME_VAR, raising=False)
        monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
        monkeypatch.setattr("compose.load_env_value", lambda _name: None)
        assert str(runtime_path()) == "/run/silvasonic"
        monkeypatch.setattr(
            "compose.load_env_value",
            lambda name: "/run/silvasonic" if name == RUNTIME_VAR else None,
        )
        assert str(runtime_path()) == "/run/silvasonic"


@pytest.mark.unit
class TestRuntimePaths:
    """Container path to host path and back, as a pure function."""

    def test_both_directions_with_the_station_values(self) -> None:
        """/run/silvasonic in the Controller is /run/user/1000/silvasonic on the host."""
        paths = RuntimePaths.of("/run/silvasonic", STATION_HOST)
        assert paths is not None
        local = Path("/run/silvasonic") / HARDWARE_ID
        host = Path(STATION_HOST) / HARDWARE_ID
        assert paths.to_host(local) == host
        assert paths.to_local(host) == local
        assert paths.to_local(paths.to_host(local)) == local

    def test_a_controller_on_the_host_has_one_path(self) -> None:
        """Either setting alone names both views, as the system tests run it."""
        for local, host in (("/srv/rt", None), (None, "/srv/rt")):
            paths = RuntimePaths.of(local, host)
            assert paths is not None
            assert paths.to_host(Path("/srv/rt/api")) == Path("/srv/rt/api")
            assert paths.to_local(Path("/srv/rt/api")) == Path("/srv/rt/api")

    def test_no_setting_no_directory(self) -> None:
        """Unset, the stage is off."""
        assert RuntimePaths.of(None, None) is None

    def test_a_path_outside_the_directory_is_refused(self) -> None:
        """A path of neither view is no runtime path at all."""
        paths = RuntimePaths.of("/run/silvasonic", STATION_HOST)
        assert paths is not None
        with pytest.raises(ValueError):
            paths.to_host(Path("/tmp/elsewhere"))
        with pytest.raises(ValueError):
            paths.to_local(Path("/run/silvasonic/x"))

    def test_the_mount_and_label_of_a_recorder_on_a_station(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """compose.yml's values: Podman gets the host path, the Controller makes its own."""
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", "/run/silvasonic")
        monkeypatch.setenv("SILVASONIC_RUNTIME_HOST_PATH", STATION_HOST)
        mount = runtime_status_mount(HARDWARE_ID)
        assert mount is not None
        assert mount.source == f"{STATION_HOST}/{HARDWARE_ID}"
        assert mount.controller_source == f"/run/silvasonic/{HARDWARE_ID}"
        assert mount.target == f"/run/silvasonic/{HARDWARE_ID}"
        spec = Tier2ServiceSpec(
            image="i",
            name="n",
            network="net",
            memory_limit="1m",
            cpu_limit=1.0,
            oom_score_adj=0,
            mounts=[mount],
        )
        assert runtime_labels(spec) == {"io.silvasonic.runtime_source": STATION_HOST}
