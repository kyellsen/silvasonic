"""Pure decision table for the A/B slot boot guard (ADR-0044 §5.4, R5).

Every boot passes through :func:`decide_guard`, a pure function with zero I/O
whose entire input space is tested to prove the guard reboots at most once:

* A valid ``autoboot.txt`` is the truth and NEVER causes a guard reboot.
* Only a missing or garbage ``autoboot.txt`` when ``state.json`` knows the
  confirmed slot and ``bootsel`` is repairable writes ``autoboot.txt`` again;
  if the firmware's partition walk booted the other slot, the guard reboots
  once after writing a valid file, so the next boot sees a valid file and
  never reboots again.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .autoboot import AutobootState, SlotId

PendingTrialStatus = Literal["none", "armed", "started"]


@dataclass(frozen=True)
class GuardInput:
    """Complete read-only observations supplied to :func:`decide_guard`."""

    booted_slot: SlotId
    is_trial: bool
    data_mounted: bool
    autoboot_state: AutobootState
    state_confirmed_slot: SlotId | None
    pending_trial_status: PendingTrialStatus
    pending_trial_target: SlotId | None
    repair_possible: bool = True
    topology_ok: bool = True


@dataclass(frozen=True)
class GuardDecision:
    """Deterministic action plan produced by :func:`decide_guard`."""

    action: str
    update_state: bool
    new_confirmed_slot: SlotId | None
    clear_pending_trial: bool
    mark_trial_started: bool
    prune_set_aside: bool
    repair_autoboot: SlotId | None
    reboot: bool
    confirm_refused_reason: str | None
    reason: str


def _file_default_slot(autoboot_state: AutobootState) -> SlotId | None:
    if autoboot_state == "valid_a":
        return "a"
    if autoboot_state == "valid_b":
        return "b"
    return None


def decide_guard(inp: GuardInput) -> GuardDecision:
    """Evaluate the guard decision table for one boot (ADR-0044 §5.4 measure 3)."""
    # Case 0: /data is not mounted — no state to read or write, never reboot from guard.
    if not inp.data_mounted:
        if inp.is_trial:
            return GuardDecision(
                action="no_data_trial",
                update_state=False,
                new_confirmed_slot=None,
                clear_pending_trial=False,
                mark_trial_started=False,
                prune_set_aside=False,
                repair_autoboot=None,
                reboot=False,
                confirm_refused_reason="data_not_mounted",
                reason="data partition not mounted during trial; confirmation unit will end trial",
            )
        return GuardDecision(
            action="no_data_plain",
            update_state=False,
            new_confirmed_slot=None,
            clear_pending_trial=False,
            mark_trial_started=False,
            prune_set_aside=False,
            repair_autoboot=None,
            reboot=False,
            confirm_refused_reason=None,
            reason="data partition not mounted on plain boot; leaving state untouched",
        )

    file_default = _file_default_slot(inp.autoboot_state)

    # Case 1: Trial boot (chosen/bootloader/tryboot == 1). Guard NEVER reboots here.
    if inp.is_trial:
        repair_target: SlotId | None = None
        if file_default is None and inp.state_confirmed_slot is not None and inp.repair_possible:
            repair_target = inp.state_confirmed_slot
        refused = "topology_conflict" if not inp.topology_ok else None
        if inp.pending_trial_status != "none" and inp.pending_trial_target == inp.booted_slot:
            return GuardDecision(
                action="trial_started",
                update_state=True,
                new_confirmed_slot=None,
                clear_pending_trial=False,
                mark_trial_started=True,
                prune_set_aside=False,
                repair_autoboot=repair_target,
                reboot=False,
                confirm_refused_reason=refused,
                reason=f"trial boot started on slot {inp.booted_slot}",
            )
        return GuardDecision(
            action="trial_started_unrecorded",
            update_state=True,
            new_confirmed_slot=None,
            clear_pending_trial=False,
            mark_trial_started=True,
            prune_set_aside=False,
            repair_autoboot=repair_target,
            reboot=False,
            confirm_refused_reason=refused,
            reason=(
                f"trial boot on slot {inp.booted_slot} had no matching armed trial in state.json"
            ),
        )

    # Case 2: Plain boot with a VALID autoboot.txt — a valid file is the truth; NEVER reboots.
    if file_default is not None:
        if file_default != inp.booted_slot:
            # Valid file whose [all] names the slot that did NOT boot (outside a trial):
            # change nothing, report, stay on booted slot.
            return GuardDecision(
                action="autoboot_mismatch_no_change",
                update_state=False,
                new_confirmed_slot=None,
                clear_pending_trial=False,
                mark_trial_started=False,
                prune_set_aside=False,
                repair_autoboot=None,
                reboot=False,
                confirm_refused_reason=None,
                reason=(
                    f"valid autoboot.txt names slot {file_default} under [all] "
                    f"but slot {inp.booted_slot} booted outside a trial; leaving state unchanged"
                ),
            )

        # file_default == inp.booted_slot
        if inp.state_confirmed_slot != inp.booted_slot:
            if inp.pending_trial_status != "none" and inp.pending_trial_target == inp.booted_slot:
                # Power cut between step 9 (autoboot commit) and step 10 (state confirmed).
                return GuardDecision(
                    action="commit_completed_by_guard",
                    update_state=True,
                    new_confirmed_slot=inp.booted_slot,
                    clear_pending_trial=True,
                    mark_trial_started=False,
                    prune_set_aside=True,
                    repair_autoboot=None,
                    reboot=False,
                    confirm_refused_reason=None,
                    reason=(
                        f"plain boot into committed slot {inp.booted_slot}; "
                        "completing interrupted step 10 confirmation"
                    ),
                )
            # Manual switch (e.g. over USB) or missing state: state follows valid autoboot.txt.
            return GuardDecision(
                action="state_followed_autoboot",
                update_state=True,
                new_confirmed_slot=inp.booted_slot,
                clear_pending_trial=inp.pending_trial_status != "none",
                mark_trial_started=False,
                prune_set_aside=False,
                repair_autoboot=None,
                reboot=False,
                confirm_refused_reason=None,
                reason=(
                    f"autoboot.txt names booted slot {inp.booted_slot} while state named "
                    f"{inp.state_confirmed_slot!r}; state updated to follow autoboot.txt"
                ),
            )

        # file_default == inp.booted_slot == inp.state_confirmed_slot
        if inp.pending_trial_status == "armed":
            return GuardDecision(
                action="trial_never_started",
                update_state=True,
                new_confirmed_slot=None,
                clear_pending_trial=True,
                mark_trial_started=False,
                prune_set_aside=False,
                repair_autoboot=None,
                reboot=False,
                confirm_refused_reason=None,
                reason=(
                    f"armed trial for slot {inp.pending_trial_target} never started; "
                    f"still on confirmed slot {inp.booted_slot}"
                ),
            )
        if inp.pending_trial_status == "started":
            return GuardDecision(
                action="trial_fallback",
                update_state=True,
                new_confirmed_slot=None,
                clear_pending_trial=True,
                mark_trial_started=False,
                prune_set_aside=False,
                repair_autoboot=None,
                reboot=False,
                confirm_refused_reason=None,
                reason=(
                    f"trial for slot {inp.pending_trial_target} did not confirm; "
                    f"fell back to confirmed slot {inp.booted_slot}"
                ),
            )
        return GuardDecision(
            action="steady",
            update_state=False,
            new_confirmed_slot=None,
            clear_pending_trial=False,
            mark_trial_started=False,
            prune_set_aside=False,
            repair_autoboot=None,
            reboot=False,
            confirm_refused_reason=None,
            reason=f"confirmed slot {inp.booted_slot} booted cleanly",
        )

    # Case 3: Plain boot with missing or garbage autoboot.txt.
    if inp.state_confirmed_slot is None:
        return GuardDecision(
            action="autoboot_corrupt_no_state",
            update_state=False,
            new_confirmed_slot=None,
            clear_pending_trial=False,
            mark_trial_started=False,
            prune_set_aside=False,
            repair_autoboot=None,
            reboot=False,
            confirm_refused_reason=None,
            reason=(
                f"autoboot.txt is {inp.autoboot_state} and state has no confirmed slot; "
                "leaving system unchanged"
            ),
        )

    if not inp.repair_possible:
        return GuardDecision(
            action="autoboot_repair_failed",
            update_state=False,
            new_confirmed_slot=None,
            clear_pending_trial=False,
            mark_trial_started=False,
            prune_set_aside=False,
            repair_autoboot=None,
            reboot=False,
            confirm_refused_reason=None,
            reason=(
                f"autoboot.txt is {inp.autoboot_state} and cannot be repaired; "
                f"staying on booted slot {inp.booted_slot}"
            ),
        )

    # Repairable missing/garbage autoboot.txt with a known confirmed slot.
    if inp.state_confirmed_slot == inp.booted_slot:
        has_pending = inp.pending_trial_status != "none"
        return GuardDecision(
            action="autoboot_repaired",
            update_state=has_pending,
            new_confirmed_slot=None,
            clear_pending_trial=has_pending,
            mark_trial_started=False,
            prune_set_aside=False,
            repair_autoboot=inp.state_confirmed_slot,
            reboot=False,
            confirm_refused_reason=None,
            reason=(
                f"repaired {inp.autoboot_state} autoboot.txt to confirmed slot "
                f"{inp.state_confirmed_slot}; already booted in confirmed slot"
            ),
        )

    # Booted the OTHER slot via firmware partition walk: repair autoboot.txt and reboot once.
    return GuardDecision(
        action="autoboot_repaired_partition_walk_reboot",
        update_state=False,
        new_confirmed_slot=None,
        clear_pending_trial=False,
        mark_trial_started=False,
        prune_set_aside=False,
        repair_autoboot=inp.state_confirmed_slot,
        reboot=True,
        confirm_refused_reason=None,
        reason=(
            f"autoboot.txt was {inp.autoboot_state} and partition walk booted slot "
            f"{inp.booted_slot} instead of confirmed slot {inp.state_confirmed_slot}; "
            "repaired autoboot.txt and rebooting once"
        ),
    )
