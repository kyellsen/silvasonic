"""Validation of the A/B slot switcher's systemd units inside a target root (ADR-0044 §5.5, R5).

``silvasonic-slot activate`` (and ``rollback``) calls :func:`validate_slot_root_units`
on the inactive slot's root filesystem before arming any trial boot.  A target
root is refused if any of the six units is missing or masked, if either unit of
the outer deadline pair lacks ``DefaultDependencies=no`` (or has it overridden by
a drop-in), if the outer deadline service does not force reboot, or if any
switcher unit orders itself before a Recorder.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

#: All six systemd units required in every A/B slot root (ADR-0044 §5.5).
REQUIRED_SLOT_UNITS: tuple[str, ...] = (
    "silvasonic-slot-guard.service",
    "silvasonic-slot-confirm.service",
    "silvasonic-slot-deadline.timer",
    "silvasonic-slot-deadline.service",
    "silvasonic-slot-outer-deadline.timer",
    "silvasonic-slot-outer-deadline.service",
)

#: The outer timer and service that MUST both set ``DefaultDependencies=no``.
OUTER_PAIR_UNITS: tuple[str, ...] = (
    "silvasonic-slot-outer-deadline.timer",
    "silvasonic-slot-outer-deadline.service",
)

#: Starting units that MUST be enabled via a ``*.wants/`` symlink inside the slot root (F10b).
REQUIRED_ENABLED_UNITS: dict[str, tuple[str, ...]] = {
    "silvasonic-slot-guard.service": ("multi-user.target.wants",),
    "silvasonic-slot-confirm.service": ("multi-user.target.wants",),
    "silvasonic-slot-deadline.timer": ("timers.target.wants", "multi-user.target.wants"),
    "silvasonic-slot-outer-deadline.timer": ("sysinit.target.wants",),
}

#: Optional first-boot acceptance unit validated when present in a slot root (ADR-0057 ND5).
#: Deliberately excluded from :data:`REQUIRED_SLOT_UNITS` so pre-ND5 slots remain armable.
FIRST_BOOT_UNIT = "silvasonic-slot-first-boot.service"

#: Optional read-only hardware inventory units validated when present (ADR-0057 hw1).
#: Deliberately excluded from :data:`REQUIRED_SLOT_UNITS` so pre-hw1 slots remain armable.
HARDWARE_INVENTORY_UNIT = "silvasonic-hardware-inventory.service"
HARDWARE_INVENTORY_TIMER = "silvasonic-hardware-inventory.timer"

#: Optional delayed microphone verification units validated when present (ADR-0057 mic1 R5/R11).
#: Deliberately excluded from :data:`REQUIRED_SLOT_UNITS` so pre-mic1 slots remain armable.
HARDWARE_MIC_VERIFY_UNIT = "silvasonic-hardware-mic-verify.service"
HARDWARE_MIC_VERIFY_TIMER = "silvasonic-hardware-mic-verify.timer"

#: Optional pull-update units validated when present (ADR-0044 §6, up2 R10).
#: Deliberately excluded from :data:`REQUIRED_SLOT_UNITS` so pre-up2 slots remain armable.
UPDATE_FETCH_UNIT = "silvasonic-update-fetch.service"
UPDATE_APPLY_UNIT = "silvasonic-update-apply.service"
UPDATE_TIMER_UNIT = "silvasonic-update.timer"

_UNIT_SEARCH_DIRS: tuple[str, ...] = (
    "etc/systemd/system",
    "usr/lib/systemd/system",
)

_FORBIDDEN_BEFORE_PREFIXES: tuple[str, ...] = (
    "silvasonic-recorder@",
    "silvasonic-capture.slice",
)


def _parse_unit_sections(text: str) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1].strip(), {})
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


def _resolve_in_root(
    slot_root: Path, path: Path, *, max_hops: int = 32
) -> tuple[Path | None, bool]:
    """Resolve ``path`` strictly inside ``slot_root`` without following host symlinks (G4).

    Returns ``(resolved_regular_file, is_masked)``. Absolute symlink targets are
    rebased onto ``slot_root``; relative escapes outside ``slot_root``, host-only
    targets, missing files, and symlink loops return ``(None, False)``. A symlink
    to ``/dev/null`` returns ``(None, True)``.
    """
    root = slot_root.resolve()
    cur = path
    for _ in range(max_hops):
        # Ensure lexical containment inside slot_root before probing lstat.
        try:
            rel = cur.relative_to(root)
        except ValueError:
            # Normalize relative '..' components against root.
            norm_str = os.path.normpath(str(cur))
            norm_path = Path(norm_str)
            if not norm_path.is_relative_to(root):
                return None, False
            cur = norm_path
            rel = cur.relative_to(root)
        # Walk each path component so intermediate symlinks are also resolved inside root.
        parts = rel.parts
        restarted = False
        walk = root
        for idx, part in enumerate(parts):
            if part in ("", "."):
                continue
            if part == "..":
                if walk == root:
                    return None, False
                walk = walk.parent
                continue
            nxt = walk / part
            try:
                st = os.lstat(nxt)
            except OSError:
                return None, False
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(nxt)
                if target == "/dev/null":
                    return None, True
                rest = parts[idx + 1 :]
                if target.startswith("/"):
                    rebased = os.path.normpath(target.lstrip("/"))
                    if rebased == ".." or rebased.startswith("../"):
                        return None, False
                    base = root if rebased == "." else root / rebased
                else:
                    combined = Path(os.path.normpath(str(walk / target)))
                    if not combined.is_relative_to(root):
                        return None, False
                    base = combined
                cur = base.joinpath(*rest) if rest else base
                restarted = True
                break
            walk = nxt
        if not restarted:
            try:
                st_final = os.lstat(walk)
            except OSError:
                return None, False
            if stat.S_ISREG(st_final.st_mode):
                return walk, False
            return None, False
    return None, False


def _merge_dropins(
    slot_root: Path, unit_name: str, base_sections: dict[str, dict[str, list[str]]]
) -> dict[str, dict[str, list[str]]]:
    merged: dict[str, dict[str, list[str]]] = {
        sec: {k: list(v) for k, v in kv.items()} for sec, kv in base_sections.items()
    }
    # Lower-precedence /usr/lib drop-ins first, then /etc drop-ins (systemd precedence).
    for rel_dir in reversed(_UNIT_SEARCH_DIRS):
        dropin_dir = slot_root / rel_dir / f"{unit_name}.d"
        if not dropin_dir.is_dir():
            continue
        for conf in sorted(dropin_dir.glob("*.conf")):
            resolved_conf, _masked = _resolve_in_root(slot_root, conf)
            if resolved_conf is None:
                continue
            parsed = _parse_unit_sections(
                resolved_conf.read_text(encoding="utf-8", errors="replace")
            )
            for sec, kv in parsed.items():
                sec_map = merged.setdefault(sec, {})
                for key, vals in kv.items():
                    sec_map.setdefault(key, []).extend(vals)
    return merged


def _resolve_unit_path(slot_root: Path, unit_name: str) -> tuple[Path | None, str | None]:
    """Locate ``unit_name`` inside ``slot_root`` respecting ``/etc`` over ``/usr/lib``."""
    for rel_dir in _UNIT_SEARCH_DIRS:
        candidate = slot_root / rel_dir / unit_name
        resolved, masked = _resolve_in_root(slot_root, candidate)
        if masked:
            return None, f"unit {unit_name} is masked (/dev/null) at {rel_dir}/{unit_name}"
        if resolved is not None:
            return resolved, None
    return None, f"missing required unit {unit_name}"


_UPDATE_UNITS: tuple[str, ...] = (
    UPDATE_FETCH_UNIT,
    UPDATE_APPLY_UNIT,
    UPDATE_TIMER_UNIT,
)


def _effective_list(sec: dict[str, list[str]], key: str) -> list[str]:
    """Resolve a systemd list-valued directive honoring empty-value resets."""
    tokens: list[str] = []
    for raw_val in sec.get(key, ()):
        if raw_val == "":
            tokens.clear()
        else:
            tokens.extend(raw_val.split())
    return tokens


def _effective_last(sec: dict[str, list[str]], key: str) -> str | None:
    """Resolve a single-valued systemd directive where the last assignment wins."""
    vals = sec.get(key)
    if not vals:
        return None
    return vals[-1]


def _validate_non_blocking_unit_sections(
    unit_name: str,
    sections: dict[str, dict[str, list[str]]],
    *,
    unit_label: str = "unit",
) -> list[str]:
    """Validate Recorder-isolation and non-rebooting ``[Unit]`` rules on parsed sections."""
    issues: list[str] = []
    unit_sec = sections.get("Unit", {})

    for tok in _effective_list(unit_sec, "Before"):
        if tok != "shutdown.target":
            issues.append(
                f"{unit_label} {unit_name} orders Before={tok} "
                "(only Before=shutdown.target is allowed)"
            )

    for dep_key in ("BindsTo", "PartOf"):
        for tok in _effective_list(unit_sec, dep_key):
            if any(tok.startswith(pfx) for pfx in _FORBIDDEN_BEFORE_PREFIXES):
                issues.append(
                    f"{unit_label} {unit_name} binds to Recorder via {dep_key}={tok} (forbidden)"
                )

    req_tokens = _effective_list(unit_sec, "Requires")
    if req_tokens:
        issues.append(f"{unit_label} {unit_name} must not set Requires={' '.join(req_tokens)}")

    for act_key in ("FailureAction", "SuccessAction", "StartLimitAction"):
        act_val = _effective_last(unit_sec, act_key)
        if act_val is not None and act_val.lower() not in ("", "none"):
            issues.append(f"{unit_label} {unit_name} must not set {act_key}={act_val!r}")

    return issues


def validate_update_unit_sections(
    unit_name: str, sections: dict[str, dict[str, list[str]]]
) -> list[str]:
    """Validate ADR-0020, ADR-0056 rule 3, and D1/R10 invariants on a parsed update unit."""
    issues = _validate_non_blocking_unit_sections(unit_name, sections, unit_label="update unit")
    svc_sec = sections.get("Service", {})

    if unit_name == UPDATE_FETCH_UNIT:
        eff_user = _effective_last(svc_sec, "User")
        if eff_user != "silvasonic-update-fetch":
            issues.append(
                f"update unit {unit_name} must set User=silvasonic-update-fetch (got {eff_user!r})"
            )
        eff_group = _effective_last(svc_sec, "Group")
        if eff_group != "silvasonic-update-fetch":
            issues.append(
                f"update unit {unit_name} must set Group=silvasonic-update-fetch "
                f"(got {eff_group!r})"
            )
        eff_ps = _effective_last(svc_sec, "ProtectSystem")
        if eff_ps != "strict":
            issues.append(f"update unit {unit_name} must set ProtectSystem=strict (got {eff_ps!r})")
        eff_nnp = _effective_last(svc_sec, "NoNewPrivileges")
        if eff_nnp is None or eff_nnp.lower() not in ("yes", "true", "1"):
            issues.append(f"update unit {unit_name} must set NoNewPrivileges=yes (got {eff_nnp!r})")
        rw_paths = _effective_list(svc_sec, "ReadWritePaths")
        if "/data/update-spool" not in rw_paths:
            issues.append(f"update unit {unit_name} must allow ReadWritePaths=/data/update-spool")
        for req_limit in ("MemoryMax", "CPUWeight", "IOWeight", "TimeoutStartSec"):
            val = _effective_last(svc_sec, req_limit)
            if not val:
                issues.append(f"update unit {unit_name} missing required limit {req_limit}=")
        oom_raw = _effective_last(svc_sec, "OOMScoreAdjust")
        try:
            oom_val = int(oom_raw) if oom_raw is not None else -1000
        except ValueError:
            oom_val = -1000
        if oom_val < 400:
            issues.append(f"update unit {unit_name} must set OOMScoreAdjust>=400 (got {oom_raw!r})")

    if unit_name == UPDATE_APPLY_UNIT:
        eff_pn = _effective_last(svc_sec, "PrivateNetwork")
        if eff_pn is None or eff_pn.lower() not in ("yes", "true", "1"):
            issues.append(f"update unit {unit_name} must set PrivateNetwork=yes (got {eff_pn!r})")
        for req_limit in ("MemoryMax", "CPUWeight", "IOWeight", "TimeoutStartSec"):
            val = _effective_last(svc_sec, req_limit)
            if not val:
                issues.append(f"update unit {unit_name} missing required limit {req_limit}=")
        oom_raw = _effective_last(svc_sec, "OOMScoreAdjust")
        try:
            oom_val = int(oom_raw) if oom_raw is not None else -1000
        except ValueError:
            oom_val = -1000
        if oom_val < 400:
            issues.append(f"update unit {unit_name} must set OOMScoreAdjust>=400 (got {oom_raw!r})")

    return issues


def validate_update_units_in_root(slot_root: Path, *, require_present: bool = False) -> list[str]:
    """Validate pull-update units (and their drop-ins) inside ``slot_root`` (M3)."""
    issues: list[str] = []
    for unit_name in _UPDATE_UNITS:
        unit_path, err = _resolve_unit_path(slot_root, unit_name)
        if unit_path is None:
            if require_present:
                issues.append(err or f"missing update unit {unit_name}")
            continue
        try:
            raw = unit_path.read_text(encoding="utf-8")
        except OSError as exc:
            issues.append(f"cannot read update unit {unit_name}: {exc}")
            continue
        if not raw.strip():
            issues.append(f"update unit {unit_name} is empty")
            continue
        merged = _merge_dropins(slot_root, unit_name, _parse_unit_sections(raw))
        issues.extend(validate_update_unit_sections(unit_name, merged))
    return issues


def validate_slot_root_units(slot_root: Path) -> list[str]:
    """Return a list of unit contract violations in ``slot_root`` (empty when valid)."""
    issues: list[str] = []
    for unit_name in REQUIRED_SLOT_UNITS:
        unit_path, err = _resolve_unit_path(slot_root, unit_name)
        if err is not None or unit_path is None:
            issues.append(err or f"missing required unit {unit_name}")
            continue
        try:
            raw = unit_path.read_text(encoding="utf-8")
        except OSError as exc:
            issues.append(f"cannot read unit {unit_name}: {exc}")
            continue
        if not raw.strip():
            issues.append(f"unit {unit_name} is empty")
            continue

        sections = _merge_dropins(slot_root, unit_name, _parse_unit_sections(raw))
        unit_sec = sections.get("Unit", {})
        svc_sec = sections.get("Service", {})

        # No switcher unit may order itself before a Recorder.
        before_tokens: list[str] = []
        for val in unit_sec.get("Before", ()):
            before_tokens.extend(val.split())
        for tok in before_tokens:
            if any(tok.startswith(pfx) for pfx in _FORBIDDEN_BEFORE_PREFIXES):
                issues.append(f"unit {unit_name} orders Before={tok} (forbidden before Recorder)")

        if unit_name in OUTER_PAIR_UNITS:
            dd_values = [v.lower() for v in unit_sec.get("DefaultDependencies", ())]
            if not dd_values or dd_values[-1] not in ("no", "false", "0"):
                issues.append(
                    f"outer unit {unit_name} must set DefaultDependencies=no "
                    f"(got {dd_values[-1]!r})"
                    if dd_values
                    else f"outer unit {unit_name} is missing DefaultDependencies=no"
                )

        if unit_name == "silvasonic-slot-outer-deadline.service":
            exec_starts = svc_sec.get("ExecStart", [])
            if not any(("--mode force" in cmd or "--force" in cmd) for cmd in exec_starts):
                issues.append(
                    "outer deadline service must invoke forced reboot (--mode force / --force)"
                )

        if unit_name == "silvasonic-slot-confirm.service":
            failure_actions = [v.lower() for v in unit_sec.get("FailureAction", ())]
            if any("reboot" in act for act in failure_actions):
                exec_conds = svc_sec.get("ExecCondition", [])
                if not any("chosen/bootloader/tryboot" in cmd for cmd in exec_conds):
                    issues.append(
                        "confirm unit with FailureAction=reboot must gate on trial boot via "
                        "ExecCondition= checking chosen/bootloader/tryboot"
                    )

    for unit_name, wants_dirs in REQUIRED_ENABLED_UNITS.items():
        enabled = False
        for rel_base in _UNIT_SEARCH_DIRS:
            for wants_dir in wants_dirs:
                link_path = slot_root / rel_base / wants_dir / unit_name
                resolved, masked = _resolve_in_root(slot_root, link_path)
                if not masked and resolved is not None and resolved.name == unit_name:
                    enabled = True
                    break
            if enabled:
                break
        if not enabled:
            issues.append(
                f"unit {unit_name} is not enabled (missing wants symlink in "
                f"{' or '.join(wants_dirs)})"
            )

    # Optional non-rebooting units: validated when present so older slot images remain armable.
    for opt_unit in (
        FIRST_BOOT_UNIT,
        HARDWARE_INVENTORY_UNIT,
        HARDWARE_INVENTORY_TIMER,
        HARDWARE_MIC_VERIFY_UNIT,
        HARDWARE_MIC_VERIFY_TIMER,
    ):
        opt_path, _opt_err = _resolve_unit_path(slot_root, opt_unit)
        if opt_path is None:
            continue
        try:
            opt_raw = opt_path.read_text(encoding="utf-8")
        except OSError as exc:
            issues.append(f"cannot read unit {opt_unit}: {exc}")
            continue
        if not opt_raw.strip():
            issues.append(f"unit {opt_unit} is empty")
            continue
        opt_sections = _merge_dropins(slot_root, opt_unit, _parse_unit_sections(opt_raw))
        opt_unit_sec = opt_sections.get("Unit", {})
        opt_svc_sec = opt_sections.get("Service", {})

        if opt_unit == FIRST_BOOT_UNIT:
            for tok in _effective_list(opt_unit_sec, "Before"):
                if any(tok.startswith(pfx) for pfx in _FORBIDDEN_BEFORE_PREFIXES):
                    issues.append(
                        f"unit {opt_unit} orders Before={tok} (forbidden before Recorder)"
                    )

            opt_fa = _effective_last(opt_unit_sec, "FailureAction")
            if opt_fa is not None and opt_fa.lower() not in ("", "none"):
                issues.append(f"unit {opt_unit} must not set FailureAction= (got {opt_fa!r})")
        else:
            issues.extend(_validate_non_blocking_unit_sections(opt_unit, opt_sections))

        if opt_unit == HARDWARE_MIC_VERIFY_UNIT:
            if not _effective_last(opt_svc_sec, "MemoryMax"):
                issues.append(f"unit {opt_unit} missing required limit MemoryMax=")
            if not (
                _effective_last(opt_svc_sec, "CPUQuota")
                or _effective_last(opt_svc_sec, "CPUWeight")
            ):
                issues.append(f"unit {opt_unit} missing required CPUQuota= or CPUWeight=")
            oom_raw = _effective_last(opt_svc_sec, "OOMScoreAdjust")
            try:
                oom_val = int(oom_raw) if oom_raw is not None else -1000
            except ValueError:
                oom_val = -1000
            if oom_val < 400:
                issues.append(f"unit {opt_unit} must set OOMScoreAdjust>=400 (got {oom_raw!r})")

    # Optional pull-update units (ADR-0044 §6, up2 R10/M3): full parsed + drop-in check.
    issues.extend(validate_update_units_in_root(slot_root, require_present=False))

    return issues
