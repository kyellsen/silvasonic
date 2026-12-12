"""Microphone persistence — insert-or-update operations for the ``microphones`` table.

Extracted from ``device_scanner.py`` to separate hardware detection (sysfs/ALSA)
from database persistence (SRP).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.controller.workspace_names import generate_workspace_name
from silvasonic.core.database.models.system import Microphone
from sqlalchemy import select

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()

# Collisions already reported by this process. The scan runs every second, so
# each colliding device is logged once instead of on every cycle (K-02).
_reported_collisions: set[tuple[str, str, str]] = set()


def _report_collision_once(
    event: str, hardware_id: str, device_info: DeviceInfo, **extra: Any
) -> None:
    """Log a device identity collision once per device and process."""
    key = (event, hardware_id, device_info.usb_bus_path or device_info.alsa_device)
    if key in _reported_collisions:
        return
    _reported_collisions.add(key)
    log.warning(
        event,
        hardware_id=hardware_id,
        alsa_device=device_info.alsa_device,
        usb_bus_path=device_info.usb_bus_path,
        **extra,
    )


def _pending_microphones(session: AsyncSession) -> list[Microphone]:
    """Microphones added in this transaction but not flushed (autoflush is off)."""
    return [obj for obj in session.new if isinstance(obj, Microphone)]


async def _serial_number_taken(session: AsyncSession, serial_number: str) -> bool:
    """Whether a stored or pending microphone already carries ``serial_number``."""
    if any(m.serial_number == serial_number for m in _pending_microphones(session)):
        return True
    result = await session.execute(
        select(Microphone.id).where(Microphone.serial_number == serial_number).limit(1)
    )
    return result.scalar_one_or_none() is not None


async def _workspace_name_taken(session: AsyncSession, microphone: Microphone, name: str) -> bool:
    """Whether another stored or in-session microphone holds the workspace ``name``."""
    for obj in (*session.new, *session.dirty):
        if isinstance(obj, Microphone) and obj is not microphone and obj.workspace_name == name:
            return True
    result = await session.execute(
        select(Microphone.id)
        .where(Microphone.workspace_name == name, Microphone.hardware_id != microphone.hardware_id)
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def _claim_workspace_name(
    session: AsyncSession, microphone: Microphone, device_info: DeviceInfo
) -> None:
    """Store the workspace name of a microphone with a profile, numbered if taken.

    The name is the Recorder's container name and workspace directory, and
    the Processor's Indexer resolves ``microphone_id`` from it; the Controller
    starts no Recorder before it is stored (``MicrophoneStateEvaluator``).

    ``workspace_name`` is UNIQUE. Two microphones of one profile can derive
    the same name (two models with one dummy serial under ``generic_usb``,
    serials ending in the same 4 characters, an old 4-character hub name),
    and the commit would then fail the scan for every device (K-02). The
    numbered name is stored here.  With ``-2`` to ``-99`` taken too, no name
    is stored and the microphone gets no Recorder; that is logged once as
    ``device_scanner.workspace_name_exhausted``.

    A name is claimed once.  After that it is the microphone's identity:
    a changed or removed profile never moves or frees it, so the Recorder's
    container, its workspace and the Indexer's lookup stay where its
    segments are (``generate_workspace_name``).
    """
    if not microphone.profile_slug or microphone.workspace_name:
        return
    name = generate_workspace_name(microphone.profile_slug, microphone)
    if not await _workspace_name_taken(session, microphone, name):
        microphone.workspace_name = name
        return
    for number in range(2, 100):
        candidate = f"{name}-{number}"
        if not await _workspace_name_taken(session, microphone, candidate):
            _report_collision_once(
                "device_scanner.duplicate_workspace_name",
                microphone.hardware_id,
                device_info,
                workspace_name=name,
                assigned=candidate,
            )
            microphone.workspace_name = candidate
            return
    _report_collision_once(
        "device_scanner.workspace_name_exhausted",
        microphone.hardware_id,
        device_info,
        workspace_name=name,
        numbered_up_to=99,
    )


def _hardware_facts(device_info: DeviceInfo) -> dict[str, Any]:
    """Facts read from the USB/ALSA device, stored in ``microphones.hardware``."""
    return {
        "alsa_card_index": device_info.alsa_card_index,
        "alsa_device": device_info.alsa_device,
        "alsa_name": device_info.alsa_name,
        "usb_vendor_id": device_info.usb_vendor_id,
        "usb_product_id": device_info.usb_product_id,
        "usb_serial": device_info.usb_serial,
        "usb_bus_path": device_info.usb_bus_path,
    }


def mark_microphone_disconnected(microphone: Microphone) -> None:
    """Transition a connected microphone row to ``disconnected`` after grace expiry."""
    microphone.connection_state = "disconnected"


async def upsert_microphone(
    device_info: DeviceInfo,
    session: AsyncSession,
    *,
    profile_slug: str | None = None,
    enrollment_state: str = "pending",
) -> Microphone:
    """Insert or update a microphone in the ``microphones`` table.

    - **New microphone:** inserts with ``connection_state=connected``, the
      given enrollment state, ``first_seen_at=last_seen_at=now()`` and
      ``name`` set to the model.
    - **Known microphone:** updates ``connection_state=connected``,
      ``last_seen_at=now()``.
    - If ``profile_slug`` is provided, sets it, with ``enrollment_state``, on
      a new microphone or on a known one still ``pending`` without a profile;
      an ``ignored`` set through the Station API stays.
    - A microphone with a profile gets its workspace name stored.

    The microphone is found by its ``hardware_id`` (the Stable Device ID).

    Identity collisions never reach the commit, where they would fail the
    whole scan for every device (K-02):

    - A second device of the same scan with the same ``hardware_id`` (two
      identical microphones sharing a dummy serial) is skipped; the first
      one keeps the row, which is returned.
    - A new microphone whose USB serial another microphone already carries
      (a different model with the same dummy serial) stores its
      ``hardware_id`` as ``serial_number`` instead.
    - An enrolled microphone whose derived workspace name another microphone
      holds gets that name with a number appended (``_claim_workspace_name``).

    Args:
        device_info: Scanned device information.
        session: Active async DB session (caller manages commit).
        profile_slug: Optional profile to assign.
        enrollment_state: Initial enrollment state (default: ``pending``).

    Returns:
        The Microphone row (new or updated).
    """
    hardware_id = device_info.stable_device_id

    pending = next((m for m in _pending_microphones(session) if m.hardware_id == hardware_id), None)
    if pending is not None:
        _report_collision_once("device_scanner.duplicate_hardware_id", hardware_id, device_info)
        return pending

    result = await session.execute(select(Microphone).where(Microphone.hardware_id == hardware_id))
    existing = result.scalar_one_or_none()

    if existing is not None:
        if existing in session.dirty:
            # Already updated by an earlier device of this scan: keep its facts.
            _report_collision_once("device_scanner.duplicate_hardware_id", hardware_id, device_info)
            return existing
        existing.connection_state = "connected"
        existing.last_seen_at = datetime.now(UTC)
        existing.model = device_info.alsa_name

        # --- BUGFIX: Sync volatile hardware state ---
        # We create a new dict to ensure SQLAlchemy registers the JSONB mutation
        updated_hardware = dict(existing.hardware) if existing.hardware else {}
        updated_hardware.update(_hardware_facts(device_info))
        existing.hardware = updated_hardware
        # --------------------------------------------

        # A profile is matched only onto a row nobody has decided on yet:
        # `ignored` (set by the Station API) and `enrolled` stay as they are.
        if (
            profile_slug and not existing.profile_slug and existing.enrollment_state == "pending"
        ):  # pragma: no cover — integration-tested
            existing.profile_slug = profile_slug
            existing.enrollment_state = enrollment_state
        await _claim_workspace_name(session, existing, device_info)
        log.debug("device_scanner.microphone_updated", hardware_id=hardware_id)
        return existing

    serial_number = device_info.usb_serial or hardware_id
    if serial_number != hardware_id and await _serial_number_taken(session, serial_number):
        _report_collision_once(
            "device_scanner.duplicate_serial_number",
            hardware_id,
            device_info,
            serial_number=serial_number,
        )
        serial_number = hardware_id

    now = datetime.now(UTC)
    microphone = Microphone(
        hardware_id=hardware_id,
        name=device_info.alsa_name,
        serial_number=serial_number,
        model=device_info.alsa_name,
        connection_state="connected",
        enrollment_state=enrollment_state,
        first_seen_at=now,
        last_seen_at=now,
        enabled=True,
        profile_slug=profile_slug,
        hardware=_hardware_facts(device_info),
    )
    session.add(microphone)
    await _claim_workspace_name(session, microphone, device_info)
    log.info("device_scanner.microphone_created", hardware_id=hardware_id)
    return microphone
