"""Shared helpers for unit-testing ``deploy/prototype/station.yml`` tasks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jinja2
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PLAYBOOK_PATH = REPO_ROOT / "deploy" / "prototype" / "station.yml"


@dataclass(frozen=True)
class EffectiveTask:
    """A leaf Ansible task with enclosing block ``when`` clauses and ``tags`` applied."""

    task: dict[str, Any]
    when_clauses: tuple[Any, ...]
    tags: frozenset[str]
    top_level_index: int


def load_station_play(path: Path = PLAYBOOK_PATH) -> dict[str, Any]:
    """Load the single play from ``deploy/prototype/station.yml``."""
    plays = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(plays, list) and len(plays) == 1
    play = plays[0]
    assert isinstance(play, dict)
    return play


def _normalize_when(raw: Any) -> tuple[Any, ...]:
    if raw is None:
        return ()
    if isinstance(raw, list):
        return tuple(raw)
    return (raw,)


def _normalize_tags(raw: Any) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        return frozenset({raw})
    return frozenset(str(tag) for tag in raw)


def flatten_tasks(
    entries: list[dict[str, Any]],
    *,
    inherited_when: tuple[Any, ...] = (),
    inherited_tags: frozenset[str] = frozenset(),
    top_level_index: int | None = None,
) -> list[EffectiveTask]:
    """Flatten nested Ansible ``block``/``rescue``/``always`` tasks with inherited metadata."""
    flattened: list[EffectiveTask] = []
    for idx, entry in enumerate(entries):
        effective_index = idx if top_level_index is None else top_level_index
        combined_when = inherited_when + _normalize_when(entry.get("when"))
        combined_tags = inherited_tags | _normalize_tags(entry.get("tags"))
        if "block" in entry:
            for section in ("block", "rescue", "always"):
                nested = entry.get(section)
                if isinstance(nested, list):
                    flattened.extend(
                        flatten_tasks(
                            nested,
                            inherited_when=combined_when,
                            inherited_tags=combined_tags,
                            top_level_index=effective_index,
                        )
                    )
        else:
            flattened.append(
                EffectiveTask(
                    task=entry,
                    when_clauses=combined_when,
                    tags=combined_tags,
                    top_level_index=effective_index,
                )
            )
    return flattened


def station_effective_tasks(play: dict[str, Any] | None = None) -> list[EffectiveTask]:
    """Return all flattened leaf tasks of the prototype station play."""
    loaded_play = load_station_play() if play is None else play
    tasks = loaded_play["tasks"]
    assert isinstance(tasks, list)
    return flatten_tasks(tasks)


def _ansible_bool(value: Any) -> bool:
    """Match Ansible's ``| bool`` filter (``ansible.plugins.filter.core.to_bool``)."""
    if value is None or isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "on", "1", "y", "t"}:
            return True
        if normalized in {"false", "no", "off", "0", "n", "f", ""}:
            return False
        raise ValueError(f"Unrecognized boolean string: {value!r}")
    if isinstance(value, int):
        return value != 0
    return bool(value)


def _ansible_result_flag(flag: str) -> Any:
    def _test(value: Any) -> bool:
        return isinstance(value, Mapping) and bool(value.get(flag, False))

    return _test


def evaluate_when(clauses: tuple[Any, ...], context: Mapping[str, Any]) -> bool:
    """Evaluate Ansible ``when:`` clauses in order with short-circuit semantics."""
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["bool"] = _ansible_bool
    env.tests["changed"] = _ansible_result_flag("changed")
    env.tests["skipped"] = _ansible_result_flag("skipped")
    env.tests["failed"] = _ansible_result_flag("failed")
    for clause in clauses:
        if isinstance(clause, bool):
            if not clause:
                return False
            continue
        expr = env.compile_expression(str(clause))
        if not bool(expr(**context)):
            return False
    return True
