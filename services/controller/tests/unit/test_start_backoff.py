"""A worker that keeps ending soon after its start waits; nothing else ever does."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from silvasonic.controller.container_spec import (
    Tier2ServiceSpec,
    build_recorder_spec,
    build_worker_spec,
)
from silvasonic.controller.start_backoff import HELD_SERVICES, StartBackoff
from silvasonic.controller.worker_registry import SYSTEM_WORKERS

_FACTORY_ENV = {
    "SILVASONIC_NETWORK": "test-net",
    "SILVASONIC_WORKSPACE_PATH": "/mnt/workspace",
    "SILVASONIC_REDIS_URL": "redis://test:6379/0",
}


def _spec(
    name: str = "silvasonic-bats", service: str = "bats", image: str = "bats:1"
) -> Tier2ServiceSpec:
    return Tier2ServiceSpec(
        image=image,
        name=name,
        network="silvasonic-net",
        labels={"io.silvasonic.service": service},
        memory_limit="512m",
        cpu_limit=1.0,
        oom_score_adj=500,
    )


def _started(backoff: StartBackoff, spec: Tier2ServiceSpec, now: float) -> bool:
    """Whether the spec, not running, may start at ``now``."""
    return spec in backoff.admit([spec], set(), now).specs


@pytest.mark.unit
class TestStartBackoff:
    def test_waits_grow_from_ten_seconds_and_stop_at_the_cap(self) -> None:
        """10, 20, 40 … s after each short run, at most 600 s."""
        backoff = StartBackoff()
        spec = _spec()
        now = 0.0
        assert _started(backoff, spec, now)
        waits = []
        for _ in range(8):
            now += 1.0  # gone again a second after its start
            admission = backoff.admit([spec], set(), now)
            assert spec not in admission.specs
            waits.append(admission.short_runs[0].delay_s)
            retry_in = admission.held[0].retry_in_s
            assert not _started(backoff, spec, now + retry_in - 0.1)
            now += retry_in
            assert _started(backoff, spec, now)
        assert waits == [10.0, 20.0, 40.0, 80.0, 160.0, 320.0, 600.0, 600.0]

    @pytest.mark.parametrize("short_runs", [1024, 1025, 1100, 10**6])
    def test_the_wait_stays_at_the_cap_however_many_short_runs(self, short_runs: int) -> None:
        """``2 ** 1024`` does not fit a float: the exponent is bounded."""
        backoff = StartBackoff()
        spec = _spec()
        assert _started(backoff, spec, 0.0)
        backoff._tracks[spec.name].short_runs = short_runs - 1
        admission = backoff.admit([spec], set(), 1.0)  # gone again: one more short run
        assert admission.short_runs[0].count == short_runs
        assert admission.short_runs[0].delay_s == 600.0
        assert admission.held[0].retry_in_s == 600.0

    def test_a_long_run_starts_the_count_again(self) -> None:
        """A container that ran 120 s or longer starts again at once, and from zero."""
        backoff = StartBackoff()
        spec = _spec()
        assert _started(backoff, spec, 0.0)
        assert not _started(backoff, spec, 1.0)  # short run 1, held 10 s
        assert _started(backoff, spec, 11.0)
        running = backoff.admit([spec], {spec.name}, 11.0 + 120.0)
        assert spec in running.specs
        assert backoff.short_runs() == {}

        gone = backoff.admit([spec], set(), 11.0 + 200.0)
        assert spec in gone.specs
        assert gone.short_runs == []

    def test_a_run_of_two_minutes_found_gone_is_no_short_run(self) -> None:
        """Gone after 120 s without a cycle in between that saw it running: not short."""
        backoff = StartBackoff()
        spec = _spec()
        assert _started(backoff, spec, 0.0)
        admission = backoff.admit([spec], set(), 120.0)
        assert spec in admission.specs
        assert admission.short_runs == []

    def test_a_new_config_starts_at_once(self) -> None:
        """A new ``config_hash`` (here another image name): no wait, count from zero."""
        backoff = StartBackoff()
        spec = _spec()
        assert _started(backoff, spec, 0.0)
        assert not _started(backoff, spec, 1.0)
        changed = _spec(image="bats:2")
        assert changed.config_hash != spec.config_hash
        assert _started(backoff, changed, 2.0)
        assert backoff.short_runs() == {}

    def test_a_recorder_is_never_held(self) -> None:
        """However often a Recorder ends at once, it starts again in the same cycle."""
        backoff = StartBackoff()
        recorder = _spec("silvasonic-recorder-mic", service="recorder")
        assert _started(backoff, recorder, 0.0)
        for second in range(1, 200):
            admission = backoff.admit([recorder], set(), float(second))
            assert recorder in admission.specs
            assert admission.held == []
            assert admission.short_runs[0].delay_s == 0.0
        assert backoff.short_runs() == {recorder.name: 199}

    def test_the_exemption_follows_the_service_label_not_the_name(self) -> None:
        """A worker named like a Recorder is held; a Recorder named otherwise is not."""
        backoff = StartBackoff()
        worker = _spec("silvasonic-recorder-like", service="birdnet")
        recorder = _spec("mic-capture", service="recorder")
        assert backoff.admit([worker, recorder], set(), 0.0).specs == [worker, recorder]
        assert backoff.admit([worker, recorder], set(), 1.0).specs == [recorder]

    def test_a_running_container_is_never_left_out(self) -> None:
        """Held or not, a container that runs stays desired, so it is never stopped."""
        backoff = StartBackoff()
        spec = _spec()
        assert _started(backoff, spec, 0.0)
        assert not _started(backoff, spec, 1.0)  # held for 10 s
        # Someone started it anyway (an operator)
        assert spec in backoff.admit([spec], {spec.name}, 2.0).specs

    def test_an_adopted_container_counts_as_one_that_has_run_long(self) -> None:
        """Found running at the Controller's start: its end is no short run."""
        backoff = StartBackoff()
        spec = _spec()
        assert spec in backoff.admit([spec], {spec.name}, 0.0).specs
        admission = backoff.admit([spec], set(), 1.0)
        assert spec in admission.specs
        assert admission.short_runs == []

    def test_a_container_no_longer_desired_is_forgotten(self) -> None:
        """Switched off and on again, a worker starts at once."""
        backoff = StartBackoff()
        spec = _spec()
        assert _started(backoff, spec, 0.0)
        assert not _started(backoff, spec, 1.0)
        backoff.admit([], set(), 2.0)
        assert _started(backoff, spec, 3.0)

    def test_steps_can_be_shortened(self) -> None:
        """The steps are parameters, so a test against Podman need not wait 10 s."""
        backoff = StartBackoff(short_run_s=5.0, first_delay_s=0.5, max_delay_s=1.0)
        spec = _spec()
        assert _started(backoff, spec, 0.0)
        assert backoff.admit([spec], set(), 0.1).short_runs[0].delay_s == 0.5
        assert _started(backoff, spec, 0.6)
        assert backoff.admit([spec], set(), 0.7).short_runs[0].delay_s == 1.0
        assert _started(backoff, spec, 1.7)
        assert backoff.admit([spec], set(), 1.8).short_runs[0].delay_s == 1.0

    def test_a_spec_without_a_service_label_is_never_held(self) -> None:
        """Only a worker may be held: a missing label fails open."""
        backoff = StartBackoff()
        spec = _spec("silvasonic-unlabelled")
        spec.labels.clear()
        assert _started(backoff, spec, 0.0)
        for second in range(1, 20):
            admission = backoff.admit([spec], set(), float(second))
            assert spec in admission.specs
            assert admission.short_runs[0].delay_s == 0.0

    def test_a_service_that_is_no_worker_is_never_held(self) -> None:
        """A new or misspelt kind of Recorder is not held like a worker."""
        backoff = StartBackoff()
        spec = _spec("silvasonic-recorder-ultrasonic", service="recorder-ultrasonic")
        assert _started(backoff, spec, 0.0)
        for second in range(1, 20):
            assert spec in backoff.admit([spec], set(), float(second)).specs

    def test_a_hold_does_not_outlast_a_change_of_service(self) -> None:
        """A name held as a worker that becomes another service starts at once."""
        backoff = StartBackoff()
        worker = _spec("silvasonic-x", service="bats")
        assert _started(backoff, worker, 0.0)
        assert not _started(backoff, worker, 1.0)  # held for 10 s
        relabelled = _spec("silvasonic-x", service="recorder")
        assert relabelled.config_hash == worker.config_hash  # labels are not hashed
        assert _started(backoff, relabelled, 2.0)

    @patch.dict("os.environ", _FACTORY_ENV)
    def test_the_recorder_spec_of_the_factory_is_never_held(self) -> None:
        """The spec ``build_recorder_spec`` builds, not one made by hand."""
        microphone = MagicMock()
        microphone.hardware_id = "0869-0389-00000000034F"
        microphone.hardware = {"alsa_device": "hw:2,0", "usb_serial": "00000000034F"}
        profile = MagicMock()
        profile.slug = "ultramic_384_evo"
        profile.config = {"audio": {"sample_rate_hz": 384000, "channels": 1}}
        recorder = build_recorder_spec(microphone, profile)

        backoff = StartBackoff()
        assert _started(backoff, recorder, 0.0)
        for second in range(1, 50):
            admission = backoff.admit([recorder], set(), float(second))
            assert recorder in admission.specs
            assert admission.held == []
        assert backoff.short_runs() == {recorder.name: 49}

    @patch.dict("os.environ", _FACTORY_ENV)
    def test_recorder_can_never_be_a_held_service(self) -> None:
        """Neither the label value nor the label of the real factory's spec is in the set."""
        microphone = MagicMock()
        microphone.hardware_id = "0869-0389-00000000034F"
        microphone.hardware = {"alsa_device": "hw:2,0", "usb_serial": "00000000034F"}
        profile = MagicMock()
        profile.slug = "ultramic_384_evo"
        profile.config = {"audio": {"sample_rate_hz": 384000, "channels": 1}}
        recorder = build_recorder_spec(microphone, profile)

        assert "recorder" not in HELD_SERVICES
        assert recorder.labels["io.silvasonic.service"] == "recorder"
        assert recorder.labels["io.silvasonic.service"] not in HELD_SERVICES
        assert recorder.labels["io.silvasonic.service"] not in StartBackoff()._held_services

    @patch.dict("os.environ", _FACTORY_ENV)
    def test_the_worker_specs_of_the_factory_are_held(self) -> None:
        """Every registry worker, as ``build_worker_spec`` builds it, may be held."""
        assert {worker.name for worker in SYSTEM_WORKERS} == HELD_SERVICES
        for worker in SYSTEM_WORKERS:
            spec = build_worker_spec(worker)
            backoff = StartBackoff()
            assert _started(backoff, spec, 0.0)
            assert not _started(backoff, spec, 1.0), worker.name

    def test_a_held_worker_started_by_someone_else_ends_its_hold(self) -> None:
        """Found running while held: the hold is gone, and its run counts from then."""
        backoff = StartBackoff()
        spec = _spec()
        assert _started(backoff, spec, 0.0)
        assert not _started(backoff, spec, 1.0)  # short run 1, held until 11 s
        assert spec in backoff.admit([spec], {spec.name}, 2.0).specs  # an operator started it
        # Gone again at 5 s: a short run counted from 2 s, held 20 s, not the old hold
        admission = backoff.admit([spec], set(), 5.0)
        assert admission.short_runs[0].count == 2
        assert admission.short_runs[0].ran_s == 3.0
        assert admission.held[0].retry_in_s == 20.0

    def test_a_held_worker_that_then_runs_long_starts_from_zero(self) -> None:
        """Its run is measured from when it was found running, not from the old start."""
        backoff = StartBackoff()
        spec = _spec()
        assert _started(backoff, spec, 0.0)
        assert not _started(backoff, spec, 1.0)
        backoff.admit([spec], {spec.name}, 2.0)
        backoff.admit([spec], {spec.name}, 100.0)
        assert backoff.short_runs() == {spec.name: 1}, "100 s from 2 s is not long yet"
        backoff.admit([spec], {spec.name}, 122.0)
        assert backoff.short_runs() == {}


@pytest.mark.unit
class TestDefer:
    """A start let through but never tried counts nothing (L1)."""

    def test_a_deferred_start_is_no_short_run(self) -> None:
        backoff = StartBackoff()
        spec = _spec()
        assert backoff.admit([spec], set(), now=0.0).specs == [spec]
        backoff.defer([spec.name])
        admission = backoff.admit([spec], set(), now=1.0)
        assert admission.specs == [spec]
        assert admission.short_runs == []

    def test_defer_never_releases_a_held_start(self) -> None:
        backoff = StartBackoff()
        spec = _spec()
        backoff.admit([spec], set(), now=0.0)
        held = backoff.admit([spec], set(), now=1.0)  # gone at once: held
        assert held.specs == []
        backoff.defer([spec.name])
        assert backoff.admit([spec], set(), now=2.0).specs == []

    def test_a_deferred_start_seen_running_counts_its_next_end(self) -> None:
        """Podman finished the start after all: a crash soon after it is a short run."""
        backoff = StartBackoff()
        spec = _spec()
        backoff.admit([spec], set(), now=0.0)
        backoff.defer([spec.name])  # the start's answer timed out
        backoff.admit([spec], {spec.name}, now=1.0)  # running after all
        admission = backoff.admit([spec], set(), now=30.0)  # and gone again
        assert [run.name for run in admission.short_runs] == [spec.name]

    def test_defer_of_an_unknown_name_does_nothing(self) -> None:
        StartBackoff().defer(["never-seen"])
