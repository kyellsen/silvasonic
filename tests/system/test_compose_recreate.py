"""System test: recreating one leaf Tier 1 container never touches neighbours (F2).

Brings up a real dependency chain matching the station stack
(``fleet-agent`` -> ``api`` -> ``redis``) with ``podman-compose up -d``
(including Podman ``--requires`` links) from an isolated copy of the
repository's ``compose.yml``, then runs ``scripts/compose.py``'s
``recreate_service()`` against the real Podman engine. Proves that:

* non-leaf services with dependents (``api``) are refused cleanly before
  touching any container;
* recreating leaf service ``fleet-agent`` replaces ONLY ``fleet-agent`` (new
  container ID and start time, updated ``.env`` values, no literal ``${``,
  Tier 1 memory, CPU and ``oom_score_adj=300`` applied);
* ``api`` and ``redis`` keep their exact container IDs and ``StartedAt``
  timestamps unchanged;
* a subsequent ``podman-compose up -d`` keeps ``fleet-agent``'s container ID
  unchanged because ``recreate`` set ``io.podman.compose.config-hash``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml
from silvasonic.test_utils.built_images import image_of, require_image

from ._system_helpers import PODMAN_CLI_TIMEOUT_S, REDIS_IMAGE, podman_stop_rm
from .conftest import PODMAN_SOCKET, SOCKET_AVAILABLE

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_ROOT / "scripts"))

import compose as compose_mod  # noqa: E402

API_IMAGE = image_of("api")
AGENT_IMAGE = image_of("fleet-agent")

pytestmark = [
    pytest.mark.system,
    pytest.mark.skipif(not SOCKET_AVAILABLE, reason=f"Podman socket not found at {PODMAN_SOCKET}"),
    pytest.mark.skipif(
        shutil.which("podman-compose") is None,
        reason="podman-compose not installed",
    ),
]


def expected_oom_score_adj(requested: int, caller_oom_score_adj: int) -> int:
    """Effective ``OomScoreAdj`` under rootless Podman's clamp (ADR-0020 §2.1).

    Without ``CAP_SYS_RESOURCE``, rootless Podman cannot lower a container's
    ``oom_score_adj`` below the caller process's own value: it clamps any lower
    request up to ``caller_oom_score_adj`` (e.g. 300 -> 500 on a CI runner
    whose own score is 500).
    """
    return max(requested, caller_oom_score_adj)


def matches_cpu_limit(host_cfg: dict[str, Any], expected_cpus: float) -> bool:
    """Whether ``HostConfig`` enforces ``expected_cpus`` via NanoCpus or CpuQuota/CpuPeriod."""
    nano = int(host_cfg.get("NanoCpus") or 0)
    if nano > 0:
        return nano == round(expected_cpus * 1_000_000_000)
    quota = int(host_cfg.get("CpuQuota") or 0)
    period = int(host_cfg.get("CpuPeriod") or 0)
    return period > 0 and abs((quota / period) - expected_cpus) < 1e-6


def _inspect_container(name: str) -> dict[str, Any]:
    result = subprocess.run(
        ["podman", "inspect", name],
        capture_output=True,
        text=True,
        timeout=PODMAN_CLI_TIMEOUT_S,
        check=True,
    )
    items = json.loads(result.stdout)
    assert len(items) == 1, f"expected one container named {name}, got {len(items)}"
    return dict(items[0])


def _podman_rm_network(name: str) -> None:
    subprocess.run(
        ["podman", "network", "rm", "-f", name],
        capture_output=True,
        timeout=PODMAN_CLI_TIMEOUT_S,
        check=False,
    )


def _isolated_compose(run_id: str) -> dict[str, Any]:
    """Derive a self-contained copy of ``compose.yml`` for redis, api and fleet-agent."""
    raw = yaml.safe_load((_ROOT / "compose.yml").read_text(encoding="utf-8"))
    net_name = f"silvasonic-f2-{run_id}"

    redis = dict(raw["services"]["redis"])
    redis["container_name"] = f"silvasonic-f2-redis-{run_id}"
    redis["image"] = REDIS_IMAGE
    redis.pop("ports", None)
    redis.pop("build", None)
    redis["volumes"] = []
    redis["networks"] = ["silvasonic-net"]

    api = dict(raw["services"]["api"])
    api["container_name"] = f"silvasonic-f2-api-{run_id}"
    api["image"] = API_IMAGE
    api.pop("ports", None)
    api.pop("build", None)
    api["depends_on"] = {"redis": {"condition": "service_started"}}
    api["networks"] = ["silvasonic-net"]

    agent = dict(raw["services"]["fleet-agent"])
    agent["container_name"] = f"silvasonic-f2-agent-{run_id}"
    agent["image"] = AGENT_IMAGE
    agent.pop("build", None)
    agent["depends_on"] = {"api": {"condition": "service_started"}}
    agent["networks"] = ["silvasonic-net"]

    return {
        "name": f"silvasonic-f2-{run_id}",
        "services": {
            "redis": redis,
            "api": api,
            "fleet-agent": agent,
        },
        "networks": {
            "silvasonic-net": {
                "driver": "bridge",
                "name": net_name,
            }
        },
    }


def _compose_up(work: Path, *, ws: Path, rt: Path, nh: Path) -> None:
    """Start the isolated stack via ``podman-compose up -d`` with real ``--requires`` links."""
    env = compose_mod._compose_subprocess_env(work, ["-f", "compose.yml"])
    env[compose_mod.WORKSPACE_VAR] = str(ws)
    env[compose_mod.RUNTIME_VAR] = str(rt)
    env[compose_mod.NETWORK_HELPER_DIR_VAR] = str(nh)
    compose_mod._prepare_dirs_for_root(work, env)
    subprocess.run(
        [
            "podman-compose",
            f"--podman-run-args=--oom-score-adj={compose_mod.TIER1_OOM_SCORE_ADJ}",
            "-f",
            "compose.yml",
            "--profile",
            "fleet",
            "up",
            "-d",
            "--no-build",
        ],
        cwd=work,
        env=env,
        timeout=PODMAN_CLI_TIMEOUT_S * 3,
        check=True,
    )


def test_recreate_fleet_agent_leaves_api_and_redis_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recreating ``fleet-agent`` replaces only it and stays stable across a later compose up."""
    require_image(API_IMAGE)
    require_image(AGENT_IMAGE)

    run_id = uuid.uuid4().hex[:8]
    work = tmp_path / f"station-{run_id}"
    work.mkdir()
    ws = work / "workspace"
    rt = work / "runtime"
    nh = work / "net-helper"
    nh.mkdir()

    compose_doc = _isolated_compose(run_id)
    (work / "compose.yml").write_text(yaml.safe_dump(compose_doc), encoding="utf-8")

    token_v1 = "sft_" + "1" * 43
    token_v2 = "sft_" + "2" * 43

    def write_env(token: str, extra: str = "") -> None:
        (work / ".env").write_text(
            f"SILVASONIC_WORKSPACE_PATH={ws}\n"
            f"SILVASONIC_RUNTIME_PATH={rt}\n"
            f"SILVASONIC_NETWORK_HELPER_DIR={nh}\n"
            "SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n"
            f"SILVASONIC_FLEET_TOKEN={token}\n" + extra,
            encoding="utf-8",
        )

    for key in list(os.environ):
        if key.startswith("SILVASONIC_"):
            monkeypatch.delenv(key, raising=False)

    write_env(token_v1)
    redis_name = compose_doc["services"]["redis"]["container_name"]
    api_name = compose_doc["services"]["api"]["container_name"]
    agent_name = compose_doc["services"]["fleet-agent"]["container_name"]
    net_name = compose_doc["networks"]["silvasonic-net"]["name"]

    try:
        # Start the stack with real podman-compose so --requires links match a station.
        _compose_up(work, ws=ws, rt=rt, nh=nh)

        redis_before = _inspect_container(redis_name)
        api_before = _inspect_container(api_name)
        agent_before = _inspect_container(agent_name)

        # Finding 6: recreating a non-leaf service is refused without touching it.
        assert compose_mod.recreate_service("api", project_root=work, check=False) != 0
        assert _inspect_container(api_name)["Id"] == api_before["Id"]

        # Rotate token and set an optional interval, leaving other optional keys unset.
        write_env(token_v2, "SILVASONIC_FLEET_REPORT_INTERVAL_S=120\n")

        assert compose_mod.recreate_service("fleet-agent", project_root=work, check=False) == 0

        redis_after = _inspect_container(redis_name)
        api_after = _inspect_container(api_name)
        agent_after = _inspect_container(agent_name)

        # Neighbouring containers must be completely untouched.
        assert redis_after["Id"] == redis_before["Id"]
        assert redis_after["State"]["StartedAt"] == redis_before["State"]["StartedAt"]
        assert api_after["Id"] == api_before["Id"]
        assert api_after["State"]["StartedAt"] == api_before["State"]["StartedAt"]

        # Target container was recreated with updated env, no literal ${, and Tier 1 QoS.
        assert agent_after["Id"] != agent_before["Id"]
        assert agent_after["State"]["StartedAt"] != agent_before["State"]["StartedAt"]

        before_host_cfg = agent_before["HostConfig"]
        host_cfg = agent_after["HostConfig"]
        # Rootless Podman clamps lower oom_score_adj requests up to the caller's own score
        # (ADR-0020 §2.1: e.g. 300 -> 500 on a CI runner whose score is 500), so the recreated
        # container must match what ``podman-compose up`` gave it on the same host.
        assert host_cfg["OomScoreAdj"] == before_host_cfg["OomScoreAdj"]
        assert host_cfg["OomScoreAdj"] >= compose_mod.TIER1_OOM_SCORE_ADJ
        assert host_cfg["Memory"] == 128 * 1024 * 1024
        assert matches_cpu_limit(host_cfg, 0.1)

        env_list = agent_after["Config"]["Env"]
        env_map = dict(entry.split("=", 1) for entry in env_list if "=" in entry)
        assert env_map["SILVASONIC_FLEET_TOKEN"] == token_v2
        assert env_map["SILVASONIC_FLEET_REPORT_INTERVAL_S"] == "120"
        assert "SILVASONIC_HEARTBEAT_INTERVAL_S" not in env_map
        assert "SILVASONIC_FLEET_ALLOW_HTTP" not in env_map
        assert all("${" not in entry for entry in env_list)

        # Finding 5: a subsequent compose up must not recreate fleet-agent again.
        _compose_up(work, ws=ws, rt=rt, nh=nh)
        assert _inspect_container(agent_name)["Id"] == agent_after["Id"]
        assert _inspect_container(api_name)["Id"] == api_before["Id"]
        assert _inspect_container(redis_name)["Id"] == redis_before["Id"]
    finally:
        for name in (agent_name, api_name, redis_name):
            podman_stop_rm(name)
        subprocess.run(
            ["podman", "pod", "rm", "-f", f"pod_silvasonic-f2-{run_id}"],
            capture_output=True,
            timeout=PODMAN_CLI_TIMEOUT_S,
            check=False,
        )
        _podman_rm_network(net_name)
