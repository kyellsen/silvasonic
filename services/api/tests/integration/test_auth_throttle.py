"""Integration tests for server-verified trusted devices and atomic throttle (R3, Q-7 #3).

Proves:
*   B1-F3 & rootlessport immunity: a verified ``trusted_devices`` cookie skips
    both the shared ``account`` bucket and the ``ip`` bucket; forged/missing/
    expired/wrong-user cookies never bypass ``account`` and never create or
    modify ``trusted_devices`` rows or ``account_device`` rows.
*   Q-7 #3 per-device failure counter: 9 consecutive failures keep trust, the
    10th deletes the ``trusted_devices`` row, a success after 8 failures resets
    ``failed_attempts`` to 0, subsequent failures fall under ``account``, and
    20 parallel failures with one valid cookie leave no row and at most 10
    trusted guesses.
*   B1-F4 rotating-username bound: 200 failed attempts with 200 distinct
    usernames leave ``<= 64`` rows in ``auth_throttle`` without leaking whether
    a username exists, while a valid ``trusted_devices`` cookie still succeeds.
*   B1-F10 atomic check + record: 20 concurrent failed attempts never exceed
    the per-window cap and run in one ``BEGIN IMMEDIATE`` transaction each.
*   Setup throttle (``__setup__``): 20 per IP / 30 global fallback, never
    exempted by any device cookie, cleared cleanly by ``clear_setup_throttle``.
"""

from __future__ import annotations

import asyncio
import secrets
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from silvasonic.api.auth.credentials import change_user_password
from silvasonic.api.auth.crypto import generate_device_id, hash_password, hash_token
from silvasonic.api.auth.throttle import (
    ACCOUNT_LIMIT,
    IP_LIMIT,
    NEW_ACCOUNT_KEY_BUDGET,
    SETUP_GLOBAL_LIMIT,
    SETUP_IP_LIMIT,
    THROTTLE_WINDOW,
    TRUSTED_DEVICE_MAX_FAILURES,
    TRUSTED_DEVICE_MAX_PER_USER,
    TRUSTED_DEVICE_TTL,
    ThrottleLease,
    acquire_login_throttle,
    acquire_setup_throttle,
    clear_setup_throttle,
    issue_trusted_device,
    release_throttle_lease,
    revoke_user_trusted_devices,
    rollback_unjudged_throttle_lease,
    verify_trusted_device,
)
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models.auth import AuthThrottle, TrustedDevice
from silvasonic.core.database.models.system import User
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.database.types import to_epoch_us
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

T0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
async def db_pair(
    tmp_path: Path,
) -> AsyncIterator[tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]]:
    """Fresh SQLite station file at head with writable async engine and sessionmaker."""
    db_path = tmp_path / "throttle.db"
    engine = create_station_engine(db_path)
    writers = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.connect() as conn:
        await conn.exec_driver_sql("SELECT 1")
    try:
        yield db_path, engine, writers
    finally:
        await engine.dispose()


async def _add_user(
    writers: async_sessionmaker[AsyncSession],
    *,
    username: str,
    role: str = "admin",
    password: str | None = None,
) -> User:
    raw_password = password if password is not None else f"pw-{secrets.token_hex(12)}"
    pw_hash = await hash_password(raw_password)
    user = User(
        username=username,
        password_hash=pw_hash,
        role=role,
        active=True,
        created_at=T0,
        updated_at=T0,
    )
    async with write(writers) as db:
        db.add(user)
    return user


@pytest.mark.integration
class TestTrustedDevicesStorageAndLifecycle:
    """Server-verified SHA-256 trusted_devices lifecycle (ADR-0034 §2, R3)."""

    async def test_issue_verify_expiry_per_user_cap_and_hash_only_storage(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Cookies store only SHA-256 hashes, expire at 365 d, and cap at 32 newest per user."""
        assert timedelta(days=365) == TRUSTED_DEVICE_TTL
        assert TRUSTED_DEVICE_MAX_PER_USER == 32
        db_path, _, writers = db_pair
        alice = await _add_user(writers, username="alice")
        bob = await _add_user(writers, username="bob", role="operator")

        async with write(writers) as db:
            row, raw_cookie = await issue_trusted_device(db, alice.id, now=T0)
        assert row.failed_attempts == 0
        assert row.expires_at == T0 + TRUSTED_DEVICE_TTL

        # Raw cookie never appears in SQLite; only its SHA-256 digest is stored.
        con = sqlite3.connect(db_path)
        try:
            raw_rows = con.execute("SELECT * FROM trusted_devices").fetchall()
        finally:
            con.close()
        assert len(raw_rows) == 1
        for col in raw_rows[0]:
            assert raw_cookie not in str(col)
        assert hash_token(raw_cookie) in raw_rows[0]

        async with writers() as db:
            # Valid 1 s before expiry; invalid at and after expiry, wrong user, forged, surrogate.
            assert (
                await verify_trusted_device(
                    db, raw_cookie, alice.id, now=T0 + TRUSTED_DEVICE_TTL - timedelta(seconds=1)
                )
                == row.token_hash
            )
            assert (
                await verify_trusted_device(db, raw_cookie, alice.id, now=T0 + TRUSTED_DEVICE_TTL)
                is None
            )
            assert await verify_trusted_device(db, raw_cookie, bob.id, now=T0) is None
            assert await verify_trusted_device(db, raw_cookie, None, now=T0) is None
            assert await verify_trusted_device(db, generate_device_id(), alice.id, now=T0) is None
            assert await verify_trusted_device(db, "", alice.id, now=T0) is None
            assert await verify_trusted_device(db, None, alice.id, now=T0) is None
            assert (
                await verify_trusted_device(db, f"{secrets.token_hex(8)}-\ud800", alice.id, now=T0)
                is None
            )

        # Issue an OLDER device for bob before alice hits the 32-device cap; alice's eviction
        # MUST NOT evict bob's older device (kills per-user scoping mutant x7).
        async with write(writers) as db:
            _, bob_cookie = await issue_trusted_device(db, bob.id, now=T0 - timedelta(hours=1))

        # Per-user cap: issuing 35 devices keeps only the 32 newest for alice.
        issued_cookies: list[str] = [raw_cookie]
        for idx in range(1, TRUSTED_DEVICE_MAX_PER_USER + 3):
            async with write(writers) as db:
                _, cookie = await issue_trusted_device(
                    db, alice.id, now=T0 + timedelta(seconds=idx)
                )
            issued_cookies.append(cookie)

        async with writers() as db:
            alice_rows = (
                (await db.execute(select(TrustedDevice).where(TrustedDevice.user_id == alice.id)))
                .scalars()
                .all()
            )
            assert len(alice_rows) == TRUSTED_DEVICE_MAX_PER_USER
            assert (
                await verify_trusted_device(db, bob_cookie, bob.id, now=T0 + timedelta(hours=1))
                is not None
            )
            for evicted in issued_cookies[:3]:
                assert (
                    await verify_trusted_device(db, evicted, alice.id, now=T0 + timedelta(hours=1))
                    is None
                )
            for kept in issued_cookies[3:]:
                assert (
                    await verify_trusted_device(db, kept, alice.id, now=T0 + timedelta(hours=1))
                    is not None
                )

        # Revoking alice's trusted devices removes all 32.
        async with write(writers) as db:
            revoked = await revoke_user_trusted_devices(db, alice.id)
        assert revoked == TRUSTED_DEVICE_MAX_PER_USER

    async def test_newly_issued_trusted_device_is_not_evicted_when_clock_steps_back(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A newly issued device survives per-user eviction even if clock stepped back (L-5)."""
        _, _, writers = db_pair
        alice = await _add_user(writers, username="alice")
        earlier_cookies: list[str] = []
        for idx in range(TRUSTED_DEVICE_MAX_PER_USER):
            async with write(writers) as db:
                _, cookie = await issue_trusted_device(
                    db, alice.id, now=T0 + timedelta(hours=1, seconds=idx)
                )
            earlier_cookies.append(cookie)

        # Clock steps back by 1 hour: the new device has an older created_at than all 32 others.
        async with write(writers) as db:
            newest_row, newest_cookie = await issue_trusted_device(db, alice.id, now=T0)

        async with writers() as db:
            rows = (
                (await db.execute(select(TrustedDevice).where(TrustedDevice.user_id == alice.id)))
                .scalars()
                .all()
            )
            assert len(rows) == TRUSTED_DEVICE_MAX_PER_USER
            assert await verify_trusted_device(db, newest_cookie, alice.id, now=T0) == (
                newest_row.token_hash
            )
            assert await verify_trusted_device(db, earlier_cookies[0], alice.id, now=T0) is None
            assert await verify_trusted_device(db, earlier_cookies[1], alice.id, now=T0) is not None


@pytest.mark.integration
class TestTrustedDeviceThrottleRules:
    """Trusted-device exemption, 10-failure revocation, and forged-cookie rejection (Q-7 #3)."""

    async def test_40_forged_cookies_throttle_after_10_and_create_no_device_rows(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """40 failed attempts with 40 random forged cookies hit 429 after 10 (B1-F3 / M3a)."""
        db_path, _, writers = db_pair
        alice = await _add_user(writers, username="alice")

        allowed = 0
        throttled = 0
        for idx in range(40):
            forged = generate_device_id()
            try:
                lease = await acquire_login_throttle(
                    writers,
                    username="alice",
                    user_id=alice.id,
                    device_cookie=forged,
                    client_ip=None,
                    now=T0 + timedelta(seconds=idx),
                )
                assert lease.trusted_device_used is False
                allowed += 1
            except ApiError as exc:
                assert exc.status == 429
                assert exc.code == "rate_limited"
                assert int(exc.headers["Retry-After"]) >= 1
                throttled += 1

        assert allowed == ACCOUNT_LIMIT == 10
        assert throttled == 30

        # Zero trusted_devices rows and zero account_device rows in auth_throttle.
        con = sqlite3.connect(db_path)
        try:
            assert con.execute("SELECT COUNT(*) FROM trusted_devices").fetchone()[0] == 0
            scopes = [r[0] for r in con.execute("SELECT scope FROM auth_throttle").fetchall()]
            assert scopes == ["account"]
            # Schema 5 CHECK constraint itself refuses account_device rows.
            with pytest.raises(sqlite3.IntegrityError):
                con.execute(
                    "INSERT INTO auth_throttle (key_hash, scope) VALUES (?, 'account_device')",
                    ("a" * 64,),
                )
        finally:
            con.close()

    async def test_verified_device_skips_saturated_account_and_ip_and_revokes_on_10th_failure(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Verified device skips saturated buckets; 9 keep trust, 10th deletes, success resets."""
        assert TRUSTED_DEVICE_MAX_FAILURES == 10
        _, _, writers = db_pair
        alice = await _add_user(writers, username="alice")
        shared_ip = "10.89.0.1"  # e.g. rootlessport forwarding address

        async with write(writers) as db:
            _, alice_cookie = await issue_trusted_device(db, alice.id, now=T0)

        # Saturate BOTH alice's shared account bucket (10) AND the shared IP bucket (20)!
        for _ in range(ACCOUNT_LIMIT):
            await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=None,
                client_ip=shared_ip,
                now=T0,
            )
        for i in range(IP_LIMIT - ACCOUNT_LIMIT):
            await acquire_login_throttle(
                writers,
                username=f"decoy-{i}",
                user_id=None,
                device_cookie=None,
                client_ip=shared_ip,
                now=T0,
            )

        # Confirm BOTH untrusted alice AND untrusted other user on shared_ip are now 429!
        with pytest.raises(ApiError) as acct_exc:
            await acquire_login_throttle(
                writers, username="alice", user_id=alice.id, client_ip=None, now=T0
            )
        assert acct_exc.value.status == 429
        with pytest.raises(ApiError) as ip_exc:
            await acquire_login_throttle(
                writers, username="fresh-user", user_id=None, client_ip=shared_ip, now=T0
            )
        assert ip_exc.value.status == 429

        # 1. Owner's verified device succeeds on the saturated IP + account (M3b)!
        lease_ok = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=alice_cookie,
            client_ip=shared_ip,
            now=T0,
        )
        assert lease_ok.trusted_device_used is True
        await release_throttle_lease(writers, lease_ok, now=T0)

        # 2. Eight consecutive failures keep the row with failed_attempts == 8, then success resets!
        for expected in range(1, 9):
            lease = await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=alice_cookie,
                client_ip=shared_ip,
                now=T0,
            )
            assert lease.trusted_device_used is True
            async with writers() as db:
                row = await db.get(TrustedDevice, hash_token(alice_cookie))
                assert row is not None
                assert row.failed_attempts == expected

        # 9th attempt succeeds -> resets failed_attempts to 0!
        lease_recover = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=alice_cookie,
            client_ip=shared_ip,
            now=T0,
        )
        assert lease_recover.trusted_device_used is True
        await release_throttle_lease(writers, lease_recover, now=T0)
        async with writers() as db:
            row = await db.get(TrustedDevice, hash_token(alice_cookie))
            assert row is not None
            assert row.failed_attempts == 0

        # 3. Nine consecutive failures keep trust; the 10th deletes the row (M3c)!
        for expected in range(1, 10):
            lease = await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=alice_cookie,
                client_ip=shared_ip,
                now=T0,
            )
            assert lease.trusted_device_used is True
            assert lease.trusted_device_deleted is False
            async with writers() as db:
                row = await db.get(TrustedDevice, hash_token(alice_cookie))
                assert row is not None
                assert row.failed_attempts == expected

        tenth = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=alice_cookie,
            client_ip=shared_ip,
            now=T0,
        )
        assert tenth.trusted_device_used is True
        assert tenth.trusted_device_deleted is True

        async with writers() as db:
            assert await db.get(TrustedDevice, hash_token(alice_cookie)) is None

        # 4. After the row is gone, the same cookie falls back to ordinary buckets -> 429!
        with pytest.raises(ApiError) as fallback_exc:
            await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=alice_cookie,
                client_ip=None,
                now=T0,
            )
        assert fallback_exc.value.status == 429

    async def test_20_parallel_failures_with_valid_device_cookie_delete_row_and_cap_at_10_trusted(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """20 parallel failures with one valid cookie leave no row and <= 10 trusted guesses."""
        _, _, writers = db_pair
        alice = await _add_user(writers, username="alice")
        async with write(writers) as db:
            _, alice_cookie = await issue_trusted_device(db, alice.id, now=T0)

        # Saturate alice's account bucket first so any attempt after the 10th gets 429.
        for _ in range(ACCOUNT_LIMIT):
            await acquire_login_throttle(
                writers, username="alice", user_id=alice.id, client_ip=None, now=T0
            )

        async def _attempt() -> ThrottleLease | ApiError:
            try:
                return await acquire_login_throttle(
                    writers,
                    username="alice",
                    user_id=alice.id,
                    device_cookie=alice_cookie,
                    client_ip=None,
                    now=T0,
                )
            except ApiError as exc:
                return exc

        outcomes = await asyncio.gather(*(_attempt() for _ in range(20)))
        trusted_leases = [
            o for o in outcomes if isinstance(o, ThrottleLease) and o.trusted_device_used
        ]
        rejected = [o for o in outcomes if isinstance(o, ApiError) and o.status == 429]

        assert len(trusted_leases) == TRUSTED_DEVICE_MAX_FAILURES == 10
        assert len(rejected) == 10
        async with writers() as db:
            assert await db.get(TrustedDevice, hash_token(alice_cookie)) is None

    async def test_unjudged_503_rollback_preserves_device_trust_and_caps_stolen_cookie_guesses(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Unjudged attempts (e.g. 503 auth_busy) undo only their own reservation (M-1)."""
        _, _, writers = db_pair
        alice = await _add_user(writers, username="alice")
        async with write(writers) as db:
            _, owner_cookie = await issue_trusted_device(db, alice.id, now=T0)
            _, stolen_cookie = await issue_trusted_device(
                db, alice.id, now=T0 + timedelta(seconds=1)
            )

        # Saturate alice's account bucket so losing device trust would mean immediate 429.
        for _ in range(ACCOUNT_LIMIT):
            await acquire_login_throttle(
                writers, username="alice", user_id=alice.id, client_ip=None, now=T0
            )

        # 1. Owner retries 10 times while Argon2 queue answers 503 auth_busy -> device stays intact.
        for idx in range(TRUSTED_DEVICE_MAX_FAILURES):
            lease = await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=owner_cookie,
                client_ip=None,
                now=T0 + timedelta(seconds=idx),
            )
            assert lease.trusted_device_used is True
            await rollback_unjudged_throttle_lease(writers, lease, now=T0 + timedelta(seconds=idx))

        async with writers() as db:
            owner_row = await db.get(TrustedDevice, hash_token(owner_cookie))
            assert owner_row is not None
            assert owner_row.failed_attempts == 0

        # 2. Stolen cookie: 8 judged failures + 1 unjudged 503 rolled back -> count stays 8, not 0!
        judged_guesses = 0
        for _ in range(8):
            lease = await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=stolen_cookie,
                client_ip=None,
                now=T0,
            )
            assert lease.trusted_device_used is True
            judged_guesses += 1

        unjudged_9th = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=stolen_cookie,
            client_ip=None,
            now=T0,
        )
        assert unjudged_9th.trusted_device_used is True
        await rollback_unjudged_throttle_lease(writers, unjudged_9th, now=T0)
        async with writers() as db:
            stolen_row = await db.get(TrustedDevice, hash_token(stolen_cookie))
            assert stolen_row is not None
            assert stolen_row.failed_attempts == 8

        # 9th judged failure -> failed_attempts == 9.
        lease_9 = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=stolen_cookie,
            client_ip=None,
            now=T0,
        )
        assert lease_9.trusted_device_used is True
        judged_guesses += 1

        # 10th attempt deletes row, hits 503, rolls back -> restored with failed_attempts == 9!
        unjudged_10th = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=stolen_cookie,
            client_ip=None,
            now=T0,
        )
        assert unjudged_10th.trusted_device_used is True
        assert unjudged_10th.trusted_device_deleted is True
        await rollback_unjudged_throttle_lease(writers, unjudged_10th, now=T0)
        async with writers() as db:
            restored_row = await db.get(TrustedDevice, hash_token(stolen_cookie))
            assert restored_row is not None
            assert restored_row.failed_attempts == TRUSTED_DEVICE_MAX_FAILURES - 1

        # 10th judged failure deletes row for good; 11th hits 429 (max 10 judged guesses total).
        tenth_judged = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=stolen_cookie,
            client_ip=None,
            now=T0,
        )
        assert tenth_judged.trusted_device_deleted is True
        judged_guesses += 1
        assert judged_guesses == TRUSTED_DEVICE_MAX_FAILURES

        with pytest.raises(ApiError) as after_ten:
            await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=stolen_cookie,
                client_ip=None,
                now=T0,
            )
        assert after_ten.value.status == 429

        # 3. Untrusted 503 rollback removes only its own slot, preserving earlier failures.
        for _ in range(3):
            await acquire_login_throttle(
                writers, username="carol", user_id=None, client_ip=None, now=T0
            )
        untrusted_503 = await acquire_login_throttle(
            writers, username="carol", user_id=None, client_ip=None, now=T0 + timedelta(seconds=1)
        )
        await rollback_unjudged_throttle_lease(
            writers, untrusted_503, now=T0 + timedelta(seconds=1)
        )
        async with writers() as db:
            carol_rows = (
                (await db.execute(select(AuthThrottle).where(AuthThrottle.scope == "account")))
                .scalars()
                .all()
            )
            carol_row = next(r for r in carol_rows if r.key_hash == hash_token("account:carol"))
            assert len(carol_row.failure_timestamps) == 3

    async def test_10th_attempt_success_cannot_revive_device_revoked_by_password_change(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A password change racing with the 10th attempt must keep the device revoked (L-1)."""
        _, _, writers = db_pair
        initial_pw = f"init-{secrets.token_hex(12)}"
        rotated_pw = f"next-{secrets.token_hex(12)}"
        alice = await _add_user(writers, username="alice", password=initial_pw)
        async with write(writers) as db:
            _, alice_cookie = await issue_trusted_device(db, alice.id, now=T0)

        for _ in range(TRUSTED_DEVICE_MAX_FAILURES - 1):
            await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=alice_cookie,
                client_ip=None,
                now=T0,
            )

        # 10th attempt acquires lease and deletes the row while password verification runs.
        tenth = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=alice_cookie,
            client_ip=None,
            now=T0,
        )
        assert tenth.trusted_device_deleted is True

        # Concurrently, password change revokes all sessions, tokens, and trusted devices.
        await change_user_password(
            writers,
            user_id=alice.id,
            current_password=initial_pw,
            new_password=rotated_pw,
            now=T0,
        )

        # The in-flight 10th attempt (checked against the old hash) now finishes and releases
        # or rolls back: neither outcome may revive the revoked device row!
        await release_throttle_lease(writers, tenth, now=T0)
        await rollback_unjudged_throttle_lease(writers, tenth, now=T0)
        async with writers() as db:
            assert await db.get(TrustedDevice, hash_token(alice_cookie)) is None

    async def test_10th_attempt_cannot_revive_device_of_deactivated_user(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Deactivating a user without changing their password still blocks 10th-attempt restore."""
        _, _, writers = db_pair
        alice = await _add_user(writers, username="alice")
        async with write(writers) as db:
            _, alice_cookie = await issue_trusted_device(db, alice.id, now=T0)

        for _ in range(TRUSTED_DEVICE_MAX_FAILURES - 1):
            await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=alice_cookie,
                client_ip=None,
                now=T0,
            )

        tenth = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=alice_cookie,
            client_ip=None,
            now=T0,
        )
        assert tenth.trusted_device_deleted is True

        # Deactivate user in place while keeping password_hash completely unchanged.
        async with write(writers) as db:
            db_user = await db.get(User, alice.id)
            assert db_user is not None
            db_user.active = False

        await release_throttle_lease(writers, tenth, now=T0)
        await rollback_unjudged_throttle_lease(writers, tenth, now=T0)
        async with writers() as db:
            assert await db.get(TrustedDevice, hash_token(alice_cookie)) is None

    async def test_10th_attempt_success_restores_trusted_device_with_zero_failures(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """If the 10th attempt succeeds, release restores the device with zero failures (M-4)."""
        _, _, writers = db_pair
        alice = await _add_user(writers, username="alice")
        async with write(writers) as db:
            _, alice_cookie = await issue_trusted_device(db, alice.id, now=T0)

        # Saturate alice's account bucket so only a restored trusted device can pass afterwards.
        for _ in range(ACCOUNT_LIMIT):
            await acquire_login_throttle(
                writers, username="alice", user_id=alice.id, client_ip=None, now=T0
            )

        for _ in range(TRUSTED_DEVICE_MAX_FAILURES - 1):
            await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=alice_cookie,
                client_ip=None,
                now=T0,
            )

        tenth = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=alice_cookie,
            client_ip=None,
            now=T0,
        )
        assert tenth.trusted_device_used is True
        assert tenth.trusted_device_deleted is True
        async with writers() as db:
            assert await db.get(TrustedDevice, hash_token(alice_cookie)) is None

        # Password matched on the 10th attempt -> row restored with failed_attempts == 0.
        await release_throttle_lease(writers, tenth, now=T0)
        async with writers() as db:
            restored = await db.get(TrustedDevice, hash_token(alice_cookie))
            assert restored is not None
            assert restored.failed_attempts == 0

        next_lease = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=alice_cookie,
            client_ip=None,
            now=T0,
        )
        assert next_lease.trusted_device_used is True

    async def test_allow_device_exemption_false_ignores_valid_trusted_device_cookie(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """allow_device_exemption=False throttles even a valid trusted_devices cookie (M-4)."""
        _, _, writers = db_pair
        alice = await _add_user(writers, username="alice")
        async with write(writers) as db:
            _, alice_cookie = await issue_trusted_device(db, alice.id, now=T0)

        # First call with exemption disabled uses the ordinary account bucket, not the device row.
        first = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=alice_cookie,
            client_ip=None,
            allow_device_exemption=False,
            now=T0,
        )
        assert first.trusted_device_used is False
        async with writers() as db:
            row = await db.get(TrustedDevice, hash_token(alice_cookie))
            assert row is not None
            assert row.failed_attempts == 0

        # Fill remaining 9 account failures; the 11th call with allow_device_exemption=False -> 429.
        for _ in range(ACCOUNT_LIMIT - 1):
            await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=alice_cookie,
                client_ip=None,
                allow_device_exemption=False,
                now=T0,
            )
        with pytest.raises(ApiError) as exc_info:
            await acquire_login_throttle(
                writers,
                username="alice",
                user_id=alice.id,
                device_cookie=alice_cookie,
                client_ip=None,
                allow_device_exemption=False,
                now=T0,
            )
        assert exc_info.value.status == 429

        # Meanwhile the same cookie WITH exemption enabled still succeeds.
        exempt = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=alice.id,
            device_cookie=alice_cookie,
            client_ip=None,
            allow_device_exemption=True,
            now=T0,
        )
        assert exempt.trusted_device_used is True

    async def test_untrusted_success_releases_own_slot_without_wiping_prior_failures(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Untrusted success removes only its own slot and never clears earlier failures (M-4)."""
        db_path, _, writers = db_pair
        client_ip = "198.51.100.7"

        # 1. 15 sequential successful untrusted sign-ins never trigger 429 and leave 0 rows (x6).
        for idx in range(ACCOUNT_LIMIT + 5):
            lease = await acquire_login_throttle(
                writers,
                username="alice",
                user_id=None,
                client_ip=client_ip,
                now=T0 + timedelta(seconds=idx),
            )
            assert lease.trusted_device_used is False
            await release_throttle_lease(writers, lease, now=T0 + timedelta(seconds=idx))

        con = sqlite3.connect(db_path)
        try:
            assert con.execute("SELECT COUNT(*) FROM auth_throttle").fetchone()[0] == 0
        finally:
            con.close()

        # 2. 3 failures + 1 success still leaves 3 failures so only 7 more fit before 429 (x6b).
        for idx in range(3):
            await acquire_login_throttle(
                writers,
                username="alice",
                user_id=None,
                client_ip=client_ip,
                now=T0 + timedelta(seconds=idx),
            )
        ok_lease = await acquire_login_throttle(
            writers,
            username="alice",
            user_id=None,
            client_ip=client_ip,
            now=T0 + timedelta(seconds=10),
        )
        await release_throttle_lease(writers, ok_lease, now=T0 + timedelta(seconds=10))

        async with writers() as db:
            acct_row = await db.get(AuthThrottle, hash_token("account:alice"))
            ip_row = await db.get(AuthThrottle, hash_token(f"ip:{client_ip}"))
            assert acct_row is not None
            assert ip_row is not None
            assert len(acct_row.failure_timestamps) == 3
            assert len(ip_row.failure_timestamps) == 3

        for idx in range(ACCOUNT_LIMIT - 3):
            await acquire_login_throttle(
                writers,
                username="alice",
                user_id=None,
                client_ip=client_ip,
                now=T0 + timedelta(seconds=20 + idx),
            )
        with pytest.raises(ApiError) as over_cap:
            await acquire_login_throttle(
                writers,
                username="alice",
                user_id=None,
                client_ip=client_ip,
                now=T0 + timedelta(seconds=40),
            )
        assert over_cap.value.status == 429


@pytest.mark.integration
class TestAtomicThrottleConcurrencyAndBounds:
    """Atomic check+record concurrency (B1-F10), rotating-username bound (B1-F4), and setup."""

    async def test_20_concurrent_untrusted_attempts_never_exceed_account_cap(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """20 parallel failed guesses against one user allow 10 in 1 BEGIN IMMEDIATE each."""
        _, engine, writers = db_pair
        alice = await _add_user(writers, username="alice")

        begin_immediate_count = 0

        def _count_begin(
            _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _execmany: bool
        ) -> None:
            nonlocal begin_immediate_count
            if statement.strip().upper().startswith("BEGIN IMMEDIATE"):
                begin_immediate_count += 1

        event.listen(engine.sync_engine, "before_cursor_execute", _count_begin)
        try:

            async def _guess() -> ThrottleLease | ApiError:
                try:
                    return await acquire_login_throttle(
                        writers,
                        username="alice",
                        user_id=alice.id,
                        device_cookie=None,
                        client_ip=None,
                        now=T0,
                    )
                except ApiError as exc:
                    return exc

            outcomes = await asyncio.gather(*(_guess() for _ in range(20)))
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _count_begin)

        allowed = [o for o in outcomes if isinstance(o, ThrottleLease)]
        rejected = [o for o in outcomes if isinstance(o, ApiError) and o.status == 429]
        assert len(allowed) == ACCOUNT_LIMIT == 10
        assert len(rejected) == 10
        # Each of the 20 attempts used exactly 1 BEGIN IMMEDIATE transaction (kills M4).
        assert begin_immediate_count == 20

    async def test_200_rotating_usernames_stay_bounded_without_enumeration_oracle(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """200 distinct rotating usernames leave <= 64 auth_throttle rows without leaking users."""
        db_path, _, writers = db_pair
        alice = await _add_user(writers, username="existing-known-user")
        async with write(writers) as db:
            _, alice_cookie = await issue_trusted_device(db, alice.id, now=T0)

        throttled_count = 0
        for idx in range(200):
            try:
                await acquire_login_throttle(
                    writers,
                    username=f"rotating-stranger-{idx:03d}",
                    user_id=None,
                    device_cookie=None,
                    client_ip=None,
                    now=T0,
                )
            except ApiError as exc:
                assert exc.status == 429
                assert int(exc.headers["Retry-After"]) >= 1
                throttled_count += 1

        assert throttled_count > 0

        con = sqlite3.connect(db_path)
        try:
            total_rows = con.execute("SELECT COUNT(*) FROM auth_throttle").fetchone()[0]
        finally:
            con.close()
        assert total_rows <= 64, f"Unbounded auth_throttle growth: {total_rows} rows"

        # No enumeration oracle: untrusted known user and untrusted unknown user BOTH get 429.
        with pytest.raises(ApiError) as known_exc:
            await acquire_login_throttle(
                writers,
                username="existing-known-user",
                user_id=alice.id,
                device_cookie=None,
                client_ip=None,
                now=T0,
            )
        with pytest.raises(ApiError) as unknown_exc:
            await acquire_login_throttle(
                writers,
                username="another-unknown-user",
                user_id=None,
                device_cookie=None,
                client_ip=None,
                now=T0,
            )
        assert known_exc.value.status == 429
        assert unknown_exc.value.status == 429
        assert known_exc.value.code == unknown_exc.value.code == "rate_limited"

        # Meanwhile alice's verified trusted device STILL succeeds immediately!
        trusted_lease = await acquire_login_throttle(
            writers,
            username="existing-known-user",
            user_id=alice.id,
            device_cookie=alice_cookie,
            client_ip=None,
            now=T0,
        )
        assert trusted_lease.trusted_device_used is True

    async def test_sliding_window_15m_boundary_and_setup_throttle_limits(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Sliding 15-min window opens at 900 s; __setup__ enforces 20/IP and 30 global."""
        assert timedelta(minutes=15) == THROTTLE_WINDOW
        assert SETUP_IP_LIMIT == 20
        assert SETUP_GLOBAL_LIMIT == 30
        _, _, writers = db_pair

        # Fill 10 attempts for bob at T0..T0+9s.
        for sec in range(ACCOUNT_LIMIT):
            await acquire_login_throttle(
                writers,
                username="bob",
                user_id=None,
                client_ip=None,
                now=T0 + timedelta(seconds=sec),
            )
        # 1 s before oldest slides out -> 429 with Retry-After: 1.
        with pytest.raises(ApiError) as before_window:
            await acquire_login_throttle(
                writers,
                username="bob",
                user_id=None,
                client_ip=None,
                now=T0 + THROTTLE_WINDOW - timedelta(seconds=1),
            )
        assert before_window.value.status == 429
        assert before_window.value.headers["Retry-After"] == "1"

        # Exactly at T0 + 15 min -> oldest slid out, 1 new attempt permitted!
        lease = await acquire_login_throttle(
            writers, username="bob", user_id=None, client_ip=None, now=T0 + THROTTLE_WINDOW
        )
        assert lease.trusted_device_used is False

        # Setup throttle: 20 per IP, 30 global fallback, cleared by clear_setup_throttle.
        for _ in range(SETUP_IP_LIMIT):
            await acquire_setup_throttle(writers, client_ip="192.0.2.10", now=T0)
        with pytest.raises(ApiError) as ip_setup_exc:
            await acquire_setup_throttle(writers, client_ip="192.0.2.10", now=T0)
        assert ip_setup_exc.value.status == 429

        # A second IP gets the remaining 10 attempts up to the 30 global cap.
        for _ in range(SETUP_GLOBAL_LIMIT - SETUP_IP_LIMIT):
            await acquire_setup_throttle(writers, client_ip="192.0.2.20", now=T0)
        with pytest.raises(ApiError) as global_setup_exc:
            await acquire_setup_throttle(writers, client_ip="192.0.2.30", now=T0)
        assert global_setup_exc.value.status == 429

        # clear_setup_throttle removes setup rows while preserving bob's account row.
        async with write(writers) as db:
            cleared = await clear_setup_throttle(db)
        assert cleared == 3  # global + 2 per-IP setup rows
        await acquire_setup_throttle(writers, client_ip="192.0.2.10", now=T0)
        async with writers() as db:
            remaining_scopes = [
                r.scope for r in (await db.execute(select(AuthThrottle))).scalars().all()
            ]
        assert "account" in remaining_scopes

    async def test_overflow_to_new_row_transition_caps_account_at_10_guesses_per_window(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Guesses via overflow cannot be doubled by a new account row 11 s later (L-2)."""
        _, _, writers = db_pair

        # 1. Fill all 63 rotating-username budget slots at T0.
        for idx in range(NEW_ACCOUNT_KEY_BUDGET):
            await acquire_login_throttle(
                writers,
                username=f"noise-a-{idx:03d}",
                user_id=None,
                client_ip=None,
                now=T0,
            )

        # At T0 + 14m50s, 10 guesses for victim land in the shared overflow bucket.
        t_before = T0 + THROTTLE_WINDOW - timedelta(seconds=10)
        guesses = 0
        for _ in range(ACCOUNT_LIMIT):
            await acquire_login_throttle(
                writers, username="victim", user_id=None, client_ip=None, now=t_before
            )
            guesses += 1

        # 11 seconds later (T0 + 15m01s), T0's 63 noise rows have aged out, but victim already
        # spent 10 guesses inside the last 15 minutes and MUST still be rate-limited!
        t_after = T0 + THROTTLE_WINDOW + timedelta(seconds=1)
        for _ in range(ACCOUNT_LIMIT):
            try:
                await acquire_login_throttle(
                    writers, username="victim", user_id=None, client_ip=None, now=t_after
                )
                guesses += 1
            except ApiError as exc:
                assert exc.status == 429
                break
        assert guesses == ACCOUNT_LIMIT

        # 2. Partial-overflow variant: 6 guesses via overflow + attempts 11 s later <= 10 total.
        t1 = T0 + timedelta(hours=1)
        for idx in range(NEW_ACCOUNT_KEY_BUDGET):
            await acquire_login_throttle(
                writers,
                username=f"noise-b-{idx:03d}",
                user_id=None,
                client_ip=None,
                now=t1,
            )
        t1_before = t1 + THROTTLE_WINDOW - timedelta(seconds=10)
        partial_guesses = 0
        for _ in range(6):
            await acquire_login_throttle(
                writers, username="victim-partial", user_id=None, client_ip=None, now=t1_before
            )
            partial_guesses += 1
        t1_after = t1 + THROTTLE_WINDOW + timedelta(seconds=1)
        for _ in range(ACCOUNT_LIMIT):
            try:
                await acquire_login_throttle(
                    writers,
                    username="victim-partial",
                    user_id=None,
                    client_ip=None,
                    now=t1_after,
                )
                partial_guesses += 1
            except ApiError as exc:
                assert exc.status == 429
                break
        assert partial_guesses == ACCOUNT_LIMIT

    async def test_successful_signins_never_exhaust_new_account_budget(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
    ) -> None:
        """Successful sign-ins return budget slots so normal logins never hit overflow (L-3)."""
        db_path, _, writers = db_pair

        # 73 sequential successful sign-ins for distinct accounts leave 0 rows and no overflow.
        for idx in range(NEW_ACCOUNT_KEY_BUDGET + 10):
            lease = await acquire_login_throttle(
                writers,
                username=f"good-user-{idx:03d}",
                user_id=None,
                client_ip=None,
                now=T0,
            )
            await release_throttle_lease(writers, lease, now=T0)

        con = sqlite3.connect(db_path)
        try:
            assert con.execute("SELECT COUNT(*) FROM auth_throttle").fetchone()[0] == 0
        finally:
            con.close()

        # Next distinct user gets its OWN account row, not the shared overflow bucket.
        fresh_lease = await acquire_login_throttle(
            writers, username="fresh-user-after-successes", user_id=None, client_ip=None, now=T0
        )
        assert fresh_lease.recorded_keys == (hash_token("account:fresh-user-after-successes"),)

    async def test_process_restart_cannot_double_rotating_username_row_cap(
        self,
        tmp_path: Path,
    ) -> None:
        """A fresh process inherits the active 15-min rotating-username bound from SQLite (L-3)."""
        restart_db = tmp_path / "restart_throttle.db"
        helper_code = (
            "import asyncio, sys\n"
            "from datetime import UTC, datetime\n"
            "from pathlib import Path\n"
            "from sqlalchemy.ext.asyncio import async_sessionmaker\n"
            "from silvasonic.api.auth.throttle import (\n"
            "    NEW_ACCOUNT_KEY_BUDGET, acquire_login_throttle,\n"
            ")\n"
            "from silvasonic.core.database.session import create_station_engine\n"
            "async def main() -> None:\n"
            "    engine = create_station_engine(Path(sys.argv[1]))\n"
            "    writers = async_sessionmaker(engine, expire_on_commit=False)\n"
            "    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)\n"
            "    try:\n"
            "        for idx in range(NEW_ACCOUNT_KEY_BUDGET):\n"
            "            await acquire_login_throttle(\n"
            "                writers, username=f'pre-restart-{idx:03d}', now=t0\n"
            "            )\n"
            "    finally:\n"
            "        await engine.dispose()\n"
            "asyncio.run(main())\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", helper_code, str(restart_db)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

        # Parent process has fresh in-process state (simulating API restart).
        restart_engine = create_station_engine(restart_db)
        restart_writers = async_sessionmaker(restart_engine, expire_on_commit=False)
        try:
            for idx in range(100):
                try:
                    await acquire_login_throttle(
                        restart_writers,
                        username=f"post-restart-{idx:03d}",
                        user_id=None,
                        client_ip=None,
                        now=T0 + timedelta(seconds=10),
                    )
                except ApiError as exc:
                    assert exc.status == 429
        finally:
            await restart_engine.dispose()

        con = sqlite3.connect(restart_db)
        try:
            row_count = con.execute("SELECT COUNT(*) FROM auth_throttle").fetchone()[0]
        finally:
            con.close()
        assert row_count <= NEW_ACCOUNT_KEY_BUDGET + 1, (
            f"Process restart doubled auth_throttle rows to {row_count}"
        )

    async def test_rotating_username_budget_rolls_open_after_15_minutes(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """After the 15-min window elapses, new distinct accounts get dedicated rows again (M-4)."""
        _, _, writers = db_pair
        for idx in range(NEW_ACCOUNT_KEY_BUDGET):
            await acquire_login_throttle(
                writers, username=f"roll-{idx:03d}", user_id=None, client_ip=None, now=T0
            )
        # 64th distinct account at T0 goes to the shared overflow bucket.
        overflow_lease = await acquire_login_throttle(
            writers, username="roll-overflow", user_id=None, client_ip=None, now=T0
        )
        assert overflow_lease.recorded_keys == (hash_token("account-overflow:"),)

        # Exactly 15 minutes later, T0's rows and overflow slot have aged out of the window.
        later = T0 + THROTTLE_WINDOW
        fresh = await acquire_login_throttle(
            writers, username="post-window-account", user_id=None, client_ip=None, now=later
        )
        assert fresh.recorded_keys == (hash_token("account:post-window-account"),)

    async def test_overflow_sentinel_username_does_not_throttle_other_accounts(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """10 failures as '__overflow__' from one IP must not throttle another user/IP (M-1)."""
        _, _, writers = db_pair
        for _ in range(ACCOUNT_LIMIT):
            await acquire_login_throttle(
                writers,
                username="__overflow__",
                user_id=None,
                client_ip="192.0.2.1",
                now=T0,
            )

        owner_lease = await acquire_login_throttle(
            writers,
            username="owner",
            user_id=None,
            client_ip="192.0.2.77",
            now=T0,
        )
        assert owner_lease.recorded_keys[0] == hash_token("account:owner")

    @pytest.mark.parametrize("sentinel", ["__overflow__", "__Overflow__ ", "  __OVERFLOW__  "])
    async def test_overflow_sentinel_username_variants_do_not_activate_overflow_bucket(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        sentinel: str,
    ) -> None:
        """Signing in as '__overflow__' (any case/whitespace) must not move others to overflow."""
        _, _, writers = db_pair
        sentinel_lease = await acquire_login_throttle(
            writers, username=sentinel, user_id=None, client_ip=None, now=T0
        )
        owner_lease = await acquire_login_throttle(
            writers, username="owner", user_id=None, client_ip=None, now=T0
        )
        assert owner_lease.recorded_keys == (hash_token("account:owner"),)
        assert owner_lease.recorded_keys != sentinel_lease.recorded_keys

    async def test_stale_throttle_row_is_indistinguishable_from_unused_name_under_overflow(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A 20h-old stale row answers 429 identically to unused names when overflow is full."""
        _, _, writers = db_pair
        # Owner mistyped password 20 hours ago (stale row still on disk before 24 h prune).
        await acquire_login_throttle(
            writers, username="alice", user_id=None, client_ip=None, now=T0 - timedelta(hours=20)
        )
        # Fill 63 active accounts + 10 overflow failures at T0.
        for idx in range(NEW_ACCOUNT_KEY_BUDGET):
            await acquire_login_throttle(
                writers, username=f"fill-{idx:03d}", user_id=None, client_ip=None, now=T0
            )
        for idx in range(ACCOUNT_LIMIT):
            await acquire_login_throttle(
                writers, username=f"ov-{idx:03d}", user_id=None, client_ip=None, now=T0
            )

        # Every probed username — unused or with a 20h-old stale row — gets 429 (no oracle).
        for probe in ("bob", "carol", "alice", "dave"):
            with pytest.raises(ApiError) as exc_info:
                await acquire_login_throttle(
                    writers, username=probe, user_id=None, client_ip=None, now=T0
                )
            assert exc_info.value.status == 429

    async def test_stale_rows_from_earlier_windows_cannot_push_active_accounts_past_64(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Re-hitting stale rows from earlier windows still keeps <= 64 active account rows."""
        db_path, _, writers = db_pair
        for idx in range(NEW_ACCOUNT_KEY_BUDGET):
            await acquire_login_throttle(
                writers,
                username=f"win-a-{idx:03d}",
                user_id=None,
                client_ip=None,
                now=T0 - timedelta(hours=2),
            )
        for idx in range(NEW_ACCOUNT_KEY_BUDGET):
            await acquire_login_throttle(
                writers,
                username=f"win-b-{idx:03d}",
                user_id=None,
                client_ip=None,
                now=T0 - timedelta(hours=1),
            )

        for prefix in ("win-a", "win-b"):
            for idx in range(NEW_ACCOUNT_KEY_BUDGET):
                try:
                    await acquire_login_throttle(
                        writers,
                        username=f"{prefix}-{idx:03d}",
                        user_id=None,
                        client_ip=None,
                        now=T0,
                    )
                except ApiError as exc:
                    assert exc.status == 429

        con = sqlite3.connect(db_path)
        try:
            active_rows = con.execute(
                "SELECT COUNT(*) FROM auth_throttle WHERE scope = 'account' AND updated_at >= ?",
                (to_epoch_us(T0),),
            ).fetchone()[0]
        finally:
            con.close()
        assert active_rows <= NEW_ACCOUNT_KEY_BUDGET + 1, (
            f"Stale rows pushed active account rows to {active_rows}"
        )

    async def test_far_future_timestamps_do_not_throttle_after_clock_step_back(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Timestamps beyond now + 15 min are ignored after a backward clock jump (L-5)."""
        _, _, writers = db_pair
        # 1. Exact boundary on _active_timestamps: +15m01s is ignored; +15m00s still throttles.
        for _ in range(ACCOUNT_LIMIT):
            await acquire_login_throttle(
                writers,
                username="clock-far",
                user_id=None,
                client_ip=None,
                now=T0 + THROTTLE_WINDOW + timedelta(seconds=1),
            )
        lease_far = await acquire_login_throttle(
            writers, username="clock-far", user_id=None, client_ip=None, now=T0
        )
        assert lease_far.recorded_keys == (hash_token("account:clock-far"),)

        for _ in range(ACCOUNT_LIMIT):
            await acquire_login_throttle(
                writers,
                username="clock-edge",
                user_id=None,
                client_ip=None,
                now=T0 + THROTTLE_WINDOW,
            )
        with pytest.raises(ApiError) as edge_exc:
            await acquire_login_throttle(
                writers, username="clock-edge", user_id=None, client_ip=None, now=T0
            )
        assert edge_exc.value.status == 429

        # 2. Far-future rows (+2h) do not consume the active rotating-username budget at T0.
        for idx in range(NEW_ACCOUNT_KEY_BUDGET):
            await acquire_login_throttle(
                writers,
                username=f"future-acct-{idx:03d}",
                user_id=None,
                client_ip=None,
                now=T0 + timedelta(hours=2),
            )
        fresh = await acquire_login_throttle(
            writers, username="after-clock-back", user_id=None, client_ip=None, now=T0
        )
        assert fresh.recorded_keys == (hash_token("account:after-clock-back"),)
