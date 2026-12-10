"""Unit tests for off-loop serialized Argon2id hashing and password policy (ADR-0034, B1-F5)."""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
import tracemalloc
import types
import unicodedata
from collections.abc import Awaitable, Callable
from typing import Literal

import pytest
from argon2 import PasswordHasher, Type
from silvasonic.api.auth import crypto
from silvasonic.apikit.problems import ApiError

#: Minimum factor by which off-loop verification must cut worst-case event-loop lag
#: compared to a synchronous verification measured in the same test run (C-5).
#: Synchronous verification stalls the loop for ~1x its own wall time (ratio ~1x),
#: while off-loop execution yields scheduling jitter (~15-50x lower on an idle host);
#: a 3x margin still fails deterministically on blocking behavior while staying stable
#: on both fast CPUs and loaded CI gates.
MIN_LAG_REDUCTION_FACTOR = 3.0

#: A synchronous call on the event loop must stall the 5 ms ticker for at least half
#: of its own wall time, proving the lag harness observes blocking calls regardless
#: of host CPU speed.
MIN_BLOCKING_WALL_SHARE = 0.5


async def _measure_loop_lag_ms(work: Callable[[], Awaitable[object]]) -> tuple[float, float]:
    """Return ``(max_loop_lag_ms, work_wall_ms)`` measured while *work* runs."""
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
    t0 = time.perf_counter()
    try:
        await work()
    finally:
        wall_ms = (time.perf_counter() - t0) * 1000.0
        done.set()
        await task
    return max(lags_ms, default=0.0), wall_ms


@pytest.mark.unit
class TestArgon2NonBlockingAndSerialized:
    """Argon2id runs off the event loop behind a concurrency limit of 1 (B1-F5, R5)."""

    async def test_verify_password_does_not_block_event_loop(self) -> None:
        """Async verify cuts event-loop lag sharply vs the old sync call in the same run."""
        hashed = await crypto.hash_password("fake-test-passphrase-2026")
        assert hashed.startswith("$argon2id$")

        async def run_async_verifications() -> None:
            for _ in range(2):
                assert await crypto.verify_password(hashed, "fake-test-passphrase-2026") is True

        async def run_old_blocking_verification() -> None:
            assert crypto.verify_password_sync(hashed, "fake-test-passphrase-2026") is True

        async_lag_ms, _ = await _measure_loop_lag_ms(run_async_verifications)
        blocking_lag_ms, blocking_wall_ms = await _measure_loop_lag_ms(
            run_old_blocking_verification
        )

        # Prove the harness catches the old synchronous behavior on any host speed (S-5, C-5).
        assert blocking_lag_ms >= blocking_wall_ms * MIN_BLOCKING_WALL_SHARE, (
            f"Expected blocking sync verify to stall loop >= {MIN_BLOCKING_WALL_SHARE:.0%} "
            f"of its {blocking_wall_ms:.1f} ms wall time, measured {blocking_lag_ms:.1f} ms"
        )
        assert async_lag_ms * MIN_LAG_REDUCTION_FACTOR < blocking_lag_ms, (
            f"Expected async verify lag ({async_lag_ms:.1f} ms) to be at least "
            f"{MIN_LAG_REDUCTION_FACTOR:g}x lower than blocking sync lag ({blocking_lag_ms:.1f} ms)"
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

        with pytest.raises(ValueError, match=str(crypto.PASSWORD_MAX_LENGTH)):
            crypto.hash_password_sync(too_long)
        # Hold the per-loop semaphore to prove hash_password refuses before queuing or hashing.
        async with crypto._loop_semaphore():
            with pytest.raises(ValueError, match=str(crypto.PASSWORD_MAX_LENGTH)):
                await asyncio.wait_for(crypto.hash_password(too_long), timeout=0.5)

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

    @pytest.mark.parametrize(
        "repeated",
        [
            "a" * 16,
            " " + "a" * 16 + " ",
            "a" * 15 + "A",
            " " * 16,
        ],
    )
    def test_repeated_single_char_refused(self, repeated: str) -> None:
        """Trivial single-character repetition is refused even if padded or mixed-case."""
        with pytest.raises(ApiError) as exc:
            crypto.validate_password_policy(repeated)
        assert exc.value.status == 422
        assert exc.value.code == "validation_failed"
        assert exc.value.errors is not None
        assert exc.value.errors[0].code == "password_too_weak"

    def test_password_matching_username_refused(self) -> None:
        """A password identical to the username is refused."""
        with pytest.raises(ApiError) as exc:
            crypto.validate_password_policy("station_operator", username="Station_Operator")
        assert exc.value.status == 422


@pytest.mark.unit
class TestPasswordUnicodeNormalization:
    """Passwords are NFKC-normalized before length, policy, hashing and verify (D-1)."""

    async def test_composed_and_decomposed_umlauts_verify_each_other(self) -> None:
        """NFC and NFD German umlauts produce mutually verifiable Argon2id hashes."""
        composed = "waldkauz-\u00e4\u00f6\u00fc-2026"
        decomposed = "waldkauz-a\u0308o\u0308u\u0308-2026"
        assert composed != decomposed

        hashed_nfc = await crypto.hash_password(composed)
        assert await crypto.verify_password(hashed_nfc, decomposed) is True
        assert crypto.verify_password_sync(hashed_nfc, decomposed) is True

        hashed_nfd = crypto.hash_password_sync(decomposed)
        assert await crypto.verify_password(hashed_nfd, composed) is True
        assert crypto.verify_password_sync(hashed_nfd, composed) is True

    async def test_compatibility_equivalents_verify_each_other(self) -> None:
        """Compatibility equivalents (e.g. ligature 'fi') verify against each other under NFKC."""
        ligature = "\ufb01eld-station-2026"
        ascii_eq = "field-station-2026"
        assert ligature != ascii_eq

        hashed_lig = await crypto.hash_password(ligature)
        assert await crypto.verify_password(hashed_lig, ascii_eq) is True
        assert crypto.verify_password_sync(hashed_lig, ascii_eq) is True

        hashed_ascii = crypto.hash_password_sync(ascii_eq)
        assert await crypto.verify_password(hashed_ascii, ligature) is True
        assert crypto.verify_password_sync(hashed_ascii, ligature) is True

    async def test_length_and_policy_boundaries_count_nfkc_form(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Min/max length, common-password checks and pre-Argon2 cap all use NFKC form."""
        # 1. NFD string with 22 raw code points that shrinks to 11 chars under NFKC -> refused.
        short_nfd = "a\u0308" * 6 + "o\u0308" * 5
        assert len(short_nfd) == 22
        with pytest.raises(ApiError) as short_exc:
            crypto.validate_password_policy(short_nfd)
        assert short_exc.value.status == 422
        assert short_exc.value.errors is not None
        assert short_exc.value.errors[0].code == "password_too_short"

        # 2. NFKC-expanding string with 7 raw code points that expands to 12 chars -> accepted.
        min_expanding = "\ufb01" * 5 + "ab"
        assert len(min_expanding) == 7
        crypto.validate_password_policy(min_expanding)

        # 3. Fullwidth common password normalizes to 'password1234' -> refused as weak.
        fullwidth_common = (
            "\uff50\uff41\uff53\uff53\uff57\uff4f\uff52\uff44\uff11\uff12\uff13\uff14"
        )
        with pytest.raises(ApiError) as weak_exc:
            crypto.validate_password_policy(fullwidth_common)
        assert weak_exc.value.status == 422
        assert weak_exc.value.errors is not None
        assert weak_exc.value.errors[0].code == "password_too_weak"

        # 4. NFD string with 511 raw code points that shrinks to exactly 256 chars -> accepted.
        max_nfd = "a\u0308" * 255 + "b"
        assert len(max_nfd) == 511
        crypto.validate_password_policy(max_nfd)
        max_nfc = "\u00e4" * 255 + "b"
        hashed_max = await crypto.hash_password(max_nfd)
        assert await crypto.verify_password(hashed_max, max_nfc) is True
        assert crypto.verify_password_sync(hashed_max, max_nfd) is True

        # 5. NFKC-expanding string with 86 raw chars ('ffi' * 86 = 258 > 256) -> refused pre-Argon2.
        expanding_overlong = "\ufb03" * 86
        assert len(expanding_overlong) == 86
        with pytest.raises(ApiError) as long_exc:
            crypto.validate_password_policy(expanding_overlong)
        assert long_exc.value.status == 422
        assert long_exc.value.errors is not None
        assert long_exc.value.errors[0].code == "password_too_long"

        class FailIfCalledHasher:
            def verify(self, _password_hash: str, _password: str) -> bool:
                raise AssertionError("Argon2 verify must not run on NFKC-overlong password")

            def hash(self, _password: str) -> str:
                raise AssertionError("Argon2 hash must not run on NFKC-overlong password")

        monkeypatch.setattr(crypto, "_hasher", FailIfCalledHasher)
        assert crypto.verify_password_sync(hashed_max, expanding_overlong) is False
        assert await crypto.verify_password(hashed_max, expanding_overlong) is False
        await crypto.verify_dummy_password(expanding_overlong)
        with pytest.raises(ValueError, match=str(crypto.PASSWORD_MAX_LENGTH)):
            crypto.hash_password_sync(expanding_overlong)
        async with crypto._loop_semaphore():
            with pytest.raises(ValueError, match=str(crypto.PASSWORD_MAX_LENGTH)):
                await asyncio.wait_for(crypto.hash_password(expanding_overlong), timeout=0.5)

    async def test_oversized_expanding_unicode_rejected_before_nfkc_without_stall_or_ram_spike(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Oversized payloads never invoke unicodedata.normalize (deterministic spy, R1)."""
        hashed = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdHNhbHRzYWx0c2FsdA$aGFzaA"
        # U+FDFA expands 18x under NFKC (200,000 -> 3,600,000 chars, >20 MiB if normalized).
        payload = "\ufdfa" * 200_000
        just_over_cap = "a" * (crypto.PASSWORD_RAW_MAX_LENGTH + 1)
        valid_pw = f"pw-{secrets.token_hex(12)}"

        class FailIfCalledHasher:
            def verify(self, _password_hash: str, _password: str) -> bool:
                raise AssertionError("Argon2 verify must not run on oversized payload")

            def hash(self, _password: str) -> str:
                raise AssertionError("Argon2 hash must not run on oversized payload")

        normalize_inputs: list[str] = []
        real_normalize = unicodedata.normalize

        def _spy_normalize(form: Literal["NFC", "NFD", "NFKC", "NFKD"], text: str) -> str:
            normalize_inputs.append(text)
            if len(text) > crypto.PASSWORD_RAW_MAX_LENGTH:
                raise AssertionError(
                    f"unicodedata.normalize called on oversized input (len={len(text)})"
                )
            return real_normalize(form, text)

        monkeypatch.setattr(crypto, "_hasher", FailIfCalledHasher)
        monkeypatch.setattr(crypto, "unicodedata", types.SimpleNamespace(normalize=_spy_normalize))

        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            for candidate in (just_over_cap, payload):
                assert await crypto.verify_password(hashed, candidate) is False
                assert crypto.verify_password_sync(hashed, candidate) is False
                await crypto.verify_dummy_password(candidate)
                with pytest.raises(ValueError, match=str(crypto.PASSWORD_MAX_LENGTH)):
                    await crypto.hash_password(candidate)
                with pytest.raises(ValueError, match=str(crypto.PASSWORD_MAX_LENGTH)):
                    crypto.hash_password_sync(candidate)
                with pytest.raises(ApiError) as policy_exc:
                    crypto.validate_password_policy(candidate)
                assert policy_exc.value.status == 422
                assert policy_exc.value.errors is not None
                assert policy_exc.value.errors[0].code == "password_too_long"

            assert normalize_inputs == []

            # Valid password with an oversized NFKC-expanding username normalizes only password.
            crypto.validate_password_policy(valid_pw, username=payload)
            assert normalize_inputs == [valid_pw]
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak_bytes < 1024 * 1024, (
            f"Oversized NFKC payload allocated {peak_bytes / (1024 * 1024):.1f} MiB"
        )

        # Maximum lossless 4:1 canonical composition shrinkage (1,021 raw -> 256 NFKC) stays valid.
        monkeypatch.undo()
        max_4to1_nfd = "\u03b1\u0313\u0300\u0345" * 255 + "x"
        max_4to1_nfc = "\u1f82" * 255 + "x"
        assert len(max_4to1_nfd) == 1021
        assert len(max_4to1_nfc) == 256
        crypto.validate_password_policy(max_4to1_nfd)
        hashed_4to1 = await crypto.hash_password(max_4to1_nfd)
        assert await crypto.verify_password(hashed_4to1, max_4to1_nfc) is True


@pytest.mark.unit
class TestLoneSurrogatesAndArgon2Queue:
    """Lone UTF-16 surrogates, bounded Argon2 wait queue and dummy-hash warmup (R1)."""

    @pytest.mark.parametrize(
        "surrogate",
        ["\ud800", "\udfff", "\ud83d"],
        ids=["high-surrogate-min", "low-surrogate-max", "unpaired-high-surrogate"],
    )
    async def test_lone_surrogates_rejected_before_nfkc_and_argon2(
        self, monkeypatch: pytest.MonkeyPatch, surrogate: str
    ) -> None:
        """Lone UTF-16 surrogates fail cleanly in every crypto entry point without NFKC/Argon2."""
        hashed = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdHNhbHRzYWx0c2FsdA$aGFzaA"
        bad_candidate = f"prefix-{secrets.token_hex(6)}-{surrogate}-suffix"

        class FailIfCalledHasher:
            def verify(self, _password_hash: str, _password: str) -> bool:
                raise AssertionError("Argon2 verify must not run on surrogate input")

            def hash(self, _password: str) -> str:
                raise AssertionError("Argon2 hash must not run on surrogate input")

        def _fail_normalize(_form: str, _text: str) -> str:
            raise AssertionError("unicodedata.normalize must not run on surrogate input")

        monkeypatch.setattr(crypto, "_hasher", FailIfCalledHasher)
        monkeypatch.setattr(crypto, "unicodedata", types.SimpleNamespace(normalize=_fail_normalize))

        with pytest.raises(ApiError) as policy_exc:
            crypto.validate_password_policy(bad_candidate, pointer="/new_password")
        assert policy_exc.value.status == 422
        assert policy_exc.value.code == "validation_failed"
        assert policy_exc.value.errors is not None
        assert len(policy_exc.value.errors) == 1
        assert policy_exc.value.errors[0].pointer == "/new_password"
        assert policy_exc.value.errors[0].code == "invalid_format"

        assert crypto.verify_password_sync(hashed, bad_candidate) is False
        assert await crypto.verify_password(hashed, bad_candidate) is False
        await crypto.verify_dummy_password(bad_candidate)

        with pytest.raises(ValueError, match=r"UTF-8|surrogate|Unicode"):
            crypto.hash_password_sync(bad_candidate)
        with pytest.raises(ValueError, match=r"UTF-8|surrogate|Unicode"):
            await crypto.hash_password(bad_candidate)

        # constant_time_equal also handles lone surrogates cleanly without crashing.
        assert crypto.constant_time_equal(bad_candidate, "plain-candidate") is False
        assert crypto.constant_time_equal("plain-candidate", bad_candidate) is False

    async def test_argon2_wait_queue_caps_waiters_and_returns_503_auth_busy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """At most ARGON2_MAX_WAITERS (8) callers may wait; overflow raises 503 auth_busy."""
        assert crypto.ARGON2_MAX_WAITERS == 8
        hashed = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdHNhbHRzYWx0c2FsdA$aGFzaA"
        candidate = f"pw-{secrets.token_hex(12)}"

        entered = threading.Event()
        release = threading.Event()
        calls = 0

        class GatedHasher:
            def verify(self, _password_hash: str, _password: str) -> bool:
                nonlocal calls
                calls += 1
                if calls == 1:
                    entered.set()
                    assert release.wait(timeout=5.0)
                return True

        monkeypatch.setattr(crypto, "_hasher", GatedHasher)

        # 1 active caller occupies the semaphore.
        active_task = asyncio.create_task(crypto.verify_password(hashed, candidate))
        deadline = time.perf_counter() + 5.0
        while not entered.is_set():
            assert time.perf_counter() < deadline
            await asyncio.sleep(0.002)

        # Fill all ARGON2_MAX_WAITERS (8) wait slots.
        waiter_tasks: list[asyncio.Task[bool]] = []
        for _ in range(crypto.ARGON2_MAX_WAITERS):
            task = asyncio.create_task(crypto.verify_password(hashed, candidate))
            waiter_tasks.append(task)
        await asyncio.sleep(0.01)

        # Next caller sees a full wait queue -> immediate 503 auth_busy with Retry-After: 2.
        with pytest.raises(ApiError) as busy_exc:
            await crypto.verify_password(hashed, candidate)
        assert busy_exc.value.status == 503
        assert busy_exc.value.code == "auth_busy"
        assert busy_exc.value.headers.get("Retry-After") == "2"

        # Cancelling one waiter frees its slot so a new waiter is accepted.
        waiter_tasks[-1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter_tasks[-1]
        replacement = asyncio.create_task(crypto.verify_password(hashed, candidate))
        await asyncio.sleep(0.01)

        # Queue is full again -> 503.
        with pytest.raises(ApiError) as busy_again:
            await crypto.verify_password(hashed, candidate)
        assert busy_again.value.status == 503
        assert busy_again.value.code == "auth_busy"

        # Releasing the active hash lets all accepted callers finish cleanly.
        release.set()
        results = await asyncio.gather(active_task, *waiter_tasks[:-1], replacement)
        assert results == [True] * (crypto.ARGON2_MAX_WAITERS + 1)

    async def test_warm_dummy_hash_populates_cache_off_event_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """warm_dummy_hash() computes the cached dummy hash on the Argon2 worker thread."""
        crypto._dummy_hash.cache_clear()
        seen_threads: list[str] = []
        real_hasher = crypto._hasher()

        class TrackingHasher:
            def hash(self, value: str) -> str:
                seen_threads.append(threading.current_thread().name)
                return real_hasher.hash(value)

        monkeypatch.setattr(crypto, "_hasher", TrackingHasher)
        try:
            await crypto.warm_dummy_hash()
            assert crypto._dummy_hash.cache_info().currsize == 1
            assert len(seen_threads) == 1
            assert seen_threads[0].startswith("silvasonic-argon2")
            assert seen_threads[0] != threading.current_thread().name

            # Second warmup reuses the cached hash without recomputing.
            await crypto.warm_dummy_hash()
            assert len(seen_threads) == 1
        finally:
            crypto._dummy_hash.cache_clear()
