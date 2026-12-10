"""Unit tests for off-loop serialized Argon2id hashing and password policy (ADR-0034, B1-F5)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable

import pytest
from argon2 import PasswordHasher, Type
from silvasonic.api.auth import crypto
from silvasonic.apikit.problems import ApiError

#: Max acceptable event-loop stall during an async Argon2id verification (ms).
#: A synchronous Argon2id call (64 MiB, t=3, p=4) stalls the loop for ~35-90 ms.
MAX_ASYNC_LOOP_LAG_MS = 20.0
MIN_BLOCKING_LOOP_LAG_MS = 25.0


async def _measure_max_loop_lag_ms(work: Callable[[], Awaitable[object]]) -> float:
    """Measure the worst event-loop delay (ms) while *work* runs."""
    interval_s = 0.005
    lags_ms: list[float] = []
    done = asyncio.Event()

    async def ticker() -> None:
        last = time.perf_counter()
        while not done.is_set():
            await asyncio.sleep(interval_s)
            now = time.perf_counter()
            lags_ms.append(max(0.0, (now - last - interval_s) * 1000.0))
            last = now

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0.015)
    try:
        await work()
    finally:
        done.set()
        await task
    return max(lags_ms, default=0.0)


@pytest.mark.unit
class TestArgon2NonBlockingAndSerialized:
    """Argon2id runs off the event loop behind a concurrency limit of 1 (B1-F5, R5)."""

    async def test_verify_password_does_not_block_event_loop(self) -> None:
        """Async verify keeps event-loop lag tiny, whereas old sync call stalls the loop."""
        hashed = await crypto.hash_password("fake-test-passphrase-2026")
        assert hashed.startswith("$argon2id$")

        async def run_async_verifications() -> None:
            for _ in range(2):
                assert await crypto.verify_password(hashed, "fake-test-passphrase-2026") is True

        async def run_old_blocking_verification() -> None:
            assert crypto.verify_password_sync(hashed, "fake-test-passphrase-2026") is True

        async_lag_ms = await _measure_max_loop_lag_ms(run_async_verifications)
        blocking_lag_ms = await _measure_max_loop_lag_ms(run_old_blocking_verification)

        # Prove the harness itself catches the old synchronous behavior (S-5).
        assert blocking_lag_ms >= MIN_BLOCKING_LOOP_LAG_MS, (
            f"Expected blocking sync verify to stall loop >= {MIN_BLOCKING_LOOP_LAG_MS} ms, "
            f"measured {blocking_lag_ms:.1f} ms"
        )
        assert async_lag_ms < MAX_ASYNC_LOOP_LAG_MS, (
            f"Async verify_password stalled event loop by {async_lag_ms:.1f} ms "
            f"(limit {MAX_ASYNC_LOOP_LAG_MS} ms)"
        )

    async def test_concurrent_verifications_never_run_in_parallel(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two or more concurrent verify_password calls execute strictly one at a time (R5)."""
        hashed = await crypto.hash_password("fake-concurrent-passphrase-2026")
        real_hasher = crypto._hasher()

        state_lock = threading.Lock()
        active = 0
        max_active = 0

        class TrackingHasher:
            def verify(self, password_hash: str, password: str) -> bool:
                nonlocal active, max_active
                with state_lock:
                    active += 1
                    max_active = max(max_active, active)
                try:
                    return bool(real_hasher.verify(password_hash, password))
                finally:
                    with state_lock:
                        active -= 1

        monkeypatch.setattr(crypto, "_hasher", TrackingHasher)

        results = await asyncio.gather(
            crypto.verify_password(hashed, "fake-concurrent-passphrase-2026"),
            crypto.verify_password(hashed, "fake-concurrent-passphrase-2026"),
            crypto.verify_password(hashed, "wrong-concurrent-passphrase-2026"),
        )
        assert results == [True, True, False]
        assert max_active == 1

    async def test_argon2id_primitives_and_rejects_non_argon2(self) -> None:
        """Hash format is Argon2id with pinned RFC 9106 parameters; legacy hashes fail."""
        hashed = await crypto.hash_password("fake-battery-staple-phrase")
        assert hashed.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
        assert await crypto.verify_password(hashed, "fake-battery-staple-phrase") is True
        assert await crypto.verify_password(hashed, "wrong-battery-staple-phrase") is False
        assert (
            await crypto.verify_password("$2b$12$abcdefghijklmnopqrstuv", "anything123456") is False
        )
        assert await crypto.verify_password("not-a-hash", "anything123456") is False
        assert crypto.needs_rehash(hashed) is False
        assert crypto.needs_rehash("not-a-hash") is True
        await crypto.verify_dummy_password("unknown-user-password-attempt")

    @pytest.mark.parametrize("variant", [Type.I, Type.D], ids=["argon2i", "argon2d"])
    async def test_verify_password_rejects_argon2i_and_argon2d_variants(
        self, variant: Type
    ) -> None:
        """Only Argon2id ($argon2id$) hashes may verify; Argon2i/Argon2d are refused (F8)."""
        password = "fake-variant-test-passphrase-2026"
        other_hash = PasswordHasher(
            time_cost=1,
            memory_cost=8192,
            parallelism=1,
            type=variant,
        ).hash(password)
        assert not other_hash.startswith("$argon2id$")

        assert crypto.verify_password_sync(other_hash, password) is False
        assert await crypto.verify_password(other_hash, password) is False
        assert crypto.needs_rehash(other_hash) is True

    async def test_cancelled_verifications_never_stack_work_or_occupy_default_pool(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cancelled callers neither queue abandoned hashes nor use default-pool threads (C-2)."""
        hashed = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdHNhbHRzYWx0c2FsdA$aGFzaA"
        first_entered = threading.Event()
        release_first = threading.Event()
        state_lock = threading.Lock()
        active = 0
        max_active = 0
        calls = 0
        worker_threads: set[str] = set()

        class GatedHasher:
            def verify(self, _password_hash: str, _password: str) -> bool:
                nonlocal active, max_active, calls
                with state_lock:
                    calls += 1
                    call_num = calls
                    active += 1
                    max_active = max(max_active, active)
                    worker_threads.add(threading.current_thread().name)
                try:
                    if call_num == 1:
                        first_entered.set()
                        assert release_first.wait(timeout=5.0)
                    return True
                finally:
                    with state_lock:
                        active -= 1

        monkeypatch.setattr(crypto, "_hasher", GatedHasher)

        first_task = asyncio.create_task(crypto.verify_password(hashed, "fake-cancel-pass-2026"))
        deadline = time.perf_counter() + 5.0
        while not first_entered.is_set():
            assert time.perf_counter() < deadline
            await asyncio.sleep(0.002)

        # Cancel the in-flight verification, then launch and cancel 5 more while it runs.
        first_task.cancel()
        await asyncio.sleep(0.005)
        queued_tasks: list[asyncio.Task[bool]] = []
        for _ in range(5):
            task = asyncio.create_task(crypto.verify_password(hashed, "fake-cancel-pass-2026"))
            await asyncio.sleep(0.002)
            task.cancel()
            queued_tasks.append(task)
        await asyncio.sleep(0.005)

        # Default asyncio thread pool must remain distinct and responsive while Argon2 is busy.
        default_pool_thread = await asyncio.to_thread(lambda: threading.current_thread().name)
        assert default_pool_thread not in worker_threads

        # Release the single in-flight worker and run one legitimate follow-up verification.
        release_first.set()
        assert await crypto.verify_password(hashed, "fake-cancel-pass-2026") is True
        await asyncio.gather(first_task, *queued_tasks, return_exceptions=True)

        assert max_active == 1
        assert len(worker_threads) == 1
        assert not any(name.startswith("asyncio_") for name in worker_threads)
        # Only the 1 in-flight cancelled call + 1 legitimate call may have run (never 7).
        assert calls == 2

    async def test_real_argon2_cancellation_keeps_single_worker_and_fast_followup(self) -> None:
        """Direct port of cancel.py: 6 cancelled verifies spawn 0 default-pool threads (C-2)."""
        hashed = await crypto.hash_password("fake-cancel-pass-2026")
        t_base = time.perf_counter()
        assert await crypto.verify_password(hashed, "fake-cancel-pass-2026") is True
        single_s = max(time.perf_counter() - t_base, 0.01)

        default_before = {th.name for th in threading.enumerate() if th.name.startswith("asyncio_")}
        tasks: list[asyncio.Task[bool]] = []
        for _ in range(6):
            task = asyncio.create_task(crypto.verify_password(hashed, "fake-cancel-pass-2026"))
            await asyncio.sleep(0.01)
            task.cancel()
            tasks.append(task)
        await asyncio.sleep(0.02)

        default_after = {th.name for th in threading.enumerate() if th.name.startswith("asyncio_")}
        argon2_threads = [
            th.name for th in threading.enumerate() if th.name.startswith("silvasonic-argon2")
        ]
        assert default_after - default_before == set()
        assert len(argon2_threads) == 1

        t0 = time.perf_counter()
        assert await crypto.verify_password(hashed, "fake-cancel-pass-2026") is True
        followup_s = time.perf_counter() - t0
        await asyncio.gather(*tasks, return_exceptions=True)

        # Follow-up waits for at most the 1 in-flight hash plus its own hash (not 6 stacked).
        assert followup_s < max(0.35, single_s * 4.5), (
            f"Follow-up verify took {followup_s * 1000:.0f} ms after 6 cancellations "
            f"(single verify {single_s * 1000:.0f} ms)"
        )

    async def test_overlong_password_is_refused_without_hashing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Passwords > PASSWORD_MAX_LENGTH are rejected without calling Argon2 (C-3)."""
        max_len_pw = "a" * (crypto.PASSWORD_MAX_LENGTH - 1) + "b"
        hashed = await crypto.hash_password(max_len_pw)
        assert await crypto.verify_password(hashed, max_len_pw) is True

        class FailIfCalledHasher:
            def verify(self, _password_hash: str, _password: str) -> bool:
                raise AssertionError("Argon2 verify must not run on overlong password")

            def hash(self, _password: str) -> str:
                raise AssertionError("Argon2 hash must not run on overlong password")

        monkeypatch.setattr(crypto, "_hasher", FailIfCalledHasher)
        too_long = "x" * (crypto.PASSWORD_MAX_LENGTH + 1)

        assert crypto.verify_password_sync(hashed, too_long) is False
        assert await crypto.verify_password(hashed, too_long) is False
        await crypto.verify_dummy_password(too_long)

    def test_token_generators_and_constant_time_equal(self) -> None:
        """Session and API tokens carry 256-bit entropy and SHA-256 hex digests."""
        raw_s, hash_s = crypto.generate_session_token()
        assert len(raw_s) >= 40
        assert len(hash_s) == 64
        assert crypto.hash_token(raw_s) == hash_s

        raw_t, prefix, hash_t = crypto.generate_api_token()
        assert raw_t.startswith("sst_")
        assert len(raw_t) == 4 + 64
        assert prefix == raw_t[:8]
        assert crypto.hash_token(raw_t) == hash_t

        assert crypto.constant_time_equal("abc", "abc") is True
        assert crypto.constant_time_equal("abc", "abd") is False


@pytest.mark.unit
class TestPasswordPolicy:
    """Password policy: >= 12 chars, <= 256 chars, no composition rules, common refused."""

    @pytest.mark.parametrize(
        "password",
        [
            "alllowercasepass",
            "waldkauz im nebel",
            "äöüß-bioakustik",
            "a" * 11 + "b",
        ],
    )
    def test_valid_passwords_accepted(self, password: str) -> None:
        """Long passwords without arbitrary composition rules pass."""
        crypto.validate_password_policy(password)

    def test_short_password_refused(self) -> None:
        """Passwords shorter than 12 characters are refused with 422."""
        with pytest.raises(ApiError) as exc:
            crypto.validate_password_policy("short123456")
        assert exc.value.status == 422
        assert exc.value.code == "validation_failed"

    def test_too_long_password_refused(self) -> None:
        """Passwords longer than 256 characters are refused with 422."""
        with pytest.raises(ApiError) as exc:
            crypto.validate_password_policy("a" * 250 + "bcdefgh")
        assert exc.value.status == 422

    @pytest.mark.parametrize("weak", sorted(crypto.COMMON_PASSWORDS)[:8])
    def test_common_passwords_refused(self, weak: str) -> None:
        """Common and leaked passwords are refused regardless of case."""
        with pytest.raises(ApiError) as exc:
            crypto.validate_password_policy(weak.upper())
        assert exc.value.status == 422
        assert exc.value.errors is not None
        assert exc.value.errors[0].code == "password_too_weak"

    def test_repeated_single_char_refused(self) -> None:
        """Trivial single-character repetition is refused."""
        with pytest.raises(ApiError) as exc:
            crypto.validate_password_policy("a" * 16)
        assert exc.value.status == 422

    def test_password_matching_username_refused(self) -> None:
        """A password identical to the username is refused."""
        with pytest.raises(ApiError) as exc:
            crypto.validate_password_policy("station_operator", username="Station_Operator")
        assert exc.value.status == 422
