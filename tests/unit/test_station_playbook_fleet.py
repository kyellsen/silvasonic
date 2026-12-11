"""Unit tests for fleet-agent selection in ``deploy/prototype/station.yml`` (R2).

The station playbook must include the ``fleet-agent`` image whenever the
station's own ``.env`` sets a non-empty ``SILVASONIC_FLEET_URL``, matching
``scripts/compose.py::fleet_agent_runs()`` (which delegates to
``scripts/common.py::load_env_value()``), rather than reading a play variable.
Every task touching ``.env`` content for this check must carry ``no_log: true``,
no play variable or non-assert task may reference ``SILVASONIC_FLEET_TOKEN``,
and the playbook must refuse fleet keys in ``silvasonic_env`` before making any
change to the host.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import common
import jinja2
import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_PLAYBOOK = _ROOT / "deploy" / "prototype" / "station.yml"
_COMPOSE = _ROOT / "compose.yml"


def _load_play() -> dict[str, Any]:
    plays = yaml.safe_load(_PLAYBOOK.read_text(encoding="utf-8"))
    assert isinstance(plays, list) and len(plays) == 1
    play = plays[0]
    assert isinstance(play, dict)
    return play


def _iter_leaf_tasks(entries: list[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    for entry in entries:
        if "block" in entry:
            for section in ("block", "rescue", "always"):
                nested = entry.get(section)
                if isinstance(nested, list):
                    yield from _iter_leaf_tasks(nested)
        else:
            yield entry


def _jinja_env() -> jinja2.Environment:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)

    def _ansible_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"true", "yes", "on", "1"}:
                return True
            if lowered in {"false", "no", "off", "0", ""}:
                return False
        return bool(value)

    env.filters["bool"] = _ansible_bool
    env.filters["from_yaml"] = yaml.safe_load
    env.filters["intersect"] = lambda a, b: [item for item in a if item in b]
    env.filters["basename"] = lambda p: Path(str(p)).name
    return env


def _find_task_by_name(tasks: list[dict[str, Any]], name: str) -> tuple[int, dict[str, Any]]:
    for idx, task in enumerate(tasks):
        if task.get("name") == name:
            return idx, task
    raise AssertionError(f"Task {name!r} not found in {_PLAYBOOK}")


def _find_fleet_env_read_task(tasks: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
    matches = [
        (idx, task)
        for idx, task in enumerate(tasks)
        if "SILVASONIC_FLEET_URL" in str(task)
        and any(
            module in task
            for module in (
                "ansible.builtin.command",
                "ansible.builtin.shell",
                "ansible.builtin.slurp",
            )
        )
    ]
    assert len(matches) == 1, f"Expected one target .env read task for fleet, found {len(matches)}"
    return matches[0]


@pytest.mark.unit
class TestStationPlaybookFleetSelection:
    """Fleet-agent image selection reads the target station's .env safely."""

    def test_playbook_is_valid_yaml_and_never_writes_fleet_token(self) -> None:
        play = _load_play()

        assert play["hosts"] == "station"
        assert isinstance(play["tasks"], list) and play["tasks"]
        assert "SILVASONIC_FLEET_TOKEN" not in str(play.get("vars", {}))
        for task in _iter_leaf_tasks(play["tasks"]):
            if "ansible.builtin.assert" in task:
                continue
            assert "SILVASONIC_FLEET_TOKEN" not in str(task)

    def test_play_refuses_fleet_keys_in_silvasonic_env_before_any_host_change(self) -> None:
        """Finding 4: fleet keys in silvasonic_env must fail before any host change or reboot."""
        play = _load_play()
        tasks = play["tasks"]
        assert_idx, assert_task = _find_task_by_name(
            tasks, "Refuse fleet settings in silvasonic_env play variable"
        )
        first_non_assert_idx = next(
            idx for idx, task in enumerate(tasks) if "ansible.builtin.assert" not in task
        )
        list_idx, _ = _find_task_by_name(tasks, "List the images the ref needs")
        write_idx, _ = _find_task_by_name(tasks, "Point the station at its own paths")
        assert assert_idx < first_non_assert_idx < list_idx < write_idx

        that = assert_task["ansible.builtin.assert"]["that"]
        assert isinstance(that, list) and that
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)

        def _all_hold(silvasonic_env: dict[str, Any]) -> bool:
            return all(
                bool(
                    yaml.safe_load(
                        env.from_string(f"{{{{ {expr} }}}}").render(silvasonic_env=silvasonic_env)
                    )
                )
                for expr in that
            )

        assert _all_hold(play["vars"]["silvasonic_env"]) is True
        assert (
            _all_hold(
                {
                    **play["vars"]["silvasonic_env"],
                    "SILVASONIC_FLEET_URL": "https://fleet.silvasonic.de",
                }
            )
            is False
        )
        assert (
            _all_hold({**play["vars"]["silvasonic_env"], "SILVASONIC_FLEET_TOKEN": "sft_EXAMPLE"})
            is False
        )

    def test_fleet_profile_comes_from_target_env_fact_not_play_var(self) -> None:
        tasks = _load_play()["tasks"]
        read_idx, read_task = _find_fleet_env_read_task(tasks)
        fact_idx, fact_task = _find_task_by_name(
            tasks, "Record whether this station enables the fleet profile"
        )
        list_idx, list_task = _find_task_by_name(tasks, "List the images the ref needs")

        assert read_idx < fact_idx < list_idx
        read_register = read_task.get("register")
        assert isinstance(read_register, str) and read_register

        fact_expr = str(fact_task["ansible.builtin.set_fact"]["silvasonic_fleet_enabled"])
        profiles_expr = list_task["vars"]["silvasonic_profiles"]
        assert "silvasonic_env" not in profiles_expr, (
            "silvasonic_profiles must not depend on the play var silvasonic_env"
        )
        assert "silvasonic_fleet_enabled" in profiles_expr

        env = _jinja_env()
        fact_tmpl = env.from_string(fact_expr)
        profiles_tmpl = env.from_string(profiles_expr)
        images_tmpl = env.from_string(list_task["ansible.builtin.set_fact"]["silvasonic_images"])
        compose_text = _COMPOSE.read_text(encoding="utf-8")

        cases = [
            # Disabled target .env must omit fleet-agent even if silvasonic_env carries the URL.
            (
                "false\n",
                {"SILVASONIC_FLEET_URL": "https://fleet.silvasonic.de"},
                "False",
                ["managed"],
                False,
            ),
            # Enabled target .env must include fleet-agent even with empty silvasonic_env.
            ("true\n", {}, "True", ["managed", "fleet"], True),
        ]
        for stdout, play_env, expected_fact, expected_profiles, expect_agent in cases:
            rendered_fact = fact_tmpl.render(
                **{read_register: {"stdout": stdout}, "silvasonic_env": play_env}
            )
            assert rendered_fact == expected_fact
            profiles = yaml.safe_load(
                profiles_tmpl.render(
                    silvasonic_fleet_enabled=rendered_fact,
                    silvasonic_env=play_env,
                )
            )
            assert profiles == expected_profiles
            images = yaml.safe_load(
                images_tmpl.render(
                    silvasonic_compose={"stdout": compose_text},
                    silvasonic_profiles=profiles,
                )
            )
            assert ("fleet-agent" in images) is expect_agent

    def test_every_task_touching_env_content_for_fleet_carries_no_log(self) -> None:
        tasks = _load_play()["tasks"]
        _, read_task = _find_fleet_env_read_task(tasks)

        assert read_task.get("no_log") is True
        assert read_task.get("changed_when") is False
        assert read_task.get("check_mode") is False

        # Every leaf task that reads or executes against .env must carry no_log: true.
        # (Pre-existing copy/lineinfile tasks on .env in # --- Configuration --- are
        # outside f2's allowed station.yml edit scope and tracked as a follow-up.)
        env_read_modules = (
            "ansible.builtin.slurp",
            "ansible.builtin.command",
            "ansible.builtin.shell",
            "ansible.builtin.raw",
        )
        checked = [
            task
            for task in _iter_leaf_tasks(tasks)
            if any(module in task and ".env" in str(task[module]) for module in env_read_modules)
        ]
        assert checked, "Expected at least one task reading .env to be guarded by no_log"
        for task in checked:
            assert task.get("no_log") is True, (
                f"Task {task.get('name')!r} reads .env without no_log"
            )

    @pytest.mark.parametrize(
        ("env_content", "expected"),
        [
            (None, False),
            ("", False),
            ("# SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n", False),
            ("  # SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n", False),
            ("SILVASONIC_FLEET_URL=\n", False),
            ("SILVASONIC_FLEET_URL=   \n", False),
            ('SILVASONIC_FLEET_URL=""\n', False),
            ("SILVASONIC_FLEET_URL=''\n", False),
            ("SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n", True),
            ('SILVASONIC_FLEET_URL="https://fleet.silvasonic.de"\n', True),
            ("SILVASONIC_FLEET_URL='https://fleet.silvasonic.de'\n", True),
            ("SILVASONIC_FLEET_URL = https://fleet.silvasonic.de\n", True),
            ("SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\nSILVASONIC_FLEET_URL=\n", True),
            ("SILVASONIC_FLEET_URL=\nSILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n", False),
        ],
        ids=[
            "missing",
            "empty-file",
            "commented",
            "indented-comment",
            "empty-value",
            "whitespace-value",
            "empty-double-quotes",
            "empty-single-quotes",
            "unquoted-url",
            "double-quoted-url",
            "single-quoted-url",
            "spaces-around-equals",
            "first-match-non-empty",
            "first-match-empty",
        ],
    )
    def test_target_env_command_matches_load_env_value_and_emits_no_secrets(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env_content: str | None,
        expected: bool,
    ) -> None:
        tasks = _load_play()["tasks"]
        _, read_task = _find_fleet_env_read_task(tasks)
        argv_template = read_task["ansible.builtin.command"]["argv"]

        env_file = tmp_path / ".env"
        if env_content is not None:
            secret_prefix = "SILVASONIC_FLEET_TOKEN=sft_EXAMPLE\n"
            env_file.write_text(secret_prefix + env_content, encoding="utf-8")

        argv = [
            sys.executable
            if arg == "python3"
            else str(arg).replace("{{ silvasonic_dir }}/.env", str(env_file))
            for arg in argv_template
        ]
        result = subprocess.run(argv, capture_output=True, text=True, check=True)

        assert result.stdout.strip() in {"true", "false"}
        assert (result.stdout.strip() == "true") is expected
        assert "sft_EXAMPLE" not in result.stdout
        assert "sft_EXAMPLE" not in result.stderr
        assert "fleet.silvasonic.de" not in result.stdout
        assert "fleet.silvasonic.de" not in result.stderr

        # Exact parity with scripts/compose.py::fleet_agent_runs() -> common.load_env_value().
        monkeypatch.setattr(common, "_ENV_FILE", env_file)
        assert bool(common.load_env_value("SILVASONIC_FLEET_URL")) is expected
