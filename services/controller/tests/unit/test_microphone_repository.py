from unittest.mock import AsyncMock, MagicMock

import pytest
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.core.database.models.system import Microphone


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    # add() is synchronous in SQLAlchemy, so we use MagicMock
    session.add = MagicMock()
    return session


@pytest.fixture
def sample_device_info() -> DeviceInfo:
    return DeviceInfo(
        alsa_card_index=2,
        alsa_device="hw:2,0",
        alsa_name="UltraMic",
        usb_vendor_id="1234",
        usb_product_id="5678",
        usb_serial="999",
        usb_bus_path="1-1",
    )


@pytest.mark.asyncio
@pytest.mark.unit
class TestMicrophoneRepositoryUpsert:
    async def test_upsert_new_microphone(
        self, mock_session: AsyncMock, sample_device_info: DeviceInfo
    ) -> None:
        """Insert a brand new microphone."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute.return_value = mock_result

        microphone = await upsert_microphone(
            sample_device_info, mock_session, profile_slug="custom", enrollment_state="enrolled"
        )

        # Asserts on the new model creation
        assert microphone.hardware_id == "1234-5678-999"
        assert microphone.serial_number == "999"
        assert microphone.model == "UltraMic"
        assert microphone.connection_state == "connected"
        assert microphone.enrollment_state == "enrolled"
        assert microphone.profile_slug == "custom"
        assert microphone.enabled is True

        # The user label starts as the model; first and last sighting are now
        assert microphone.name == "UltraMic"
        assert microphone.first_seen_at is not None
        assert microphone.last_seen_at == microphone.first_seen_at

        # Ensure the volatile hardware state is persisted
        assert microphone.hardware["alsa_card_index"] == 2
        assert microphone.hardware["alsa_device"] == "hw:2,0"
        assert microphone.hardware["alsa_name"] == "UltraMic"
        assert microphone.hardware["usb_vendor_id"] == "1234"
        assert microphone.hardware["usb_product_id"] == "5678"
        assert microphone.hardware["usb_serial"] == "999"
        assert microphone.hardware["usb_bus_path"] == "1-1"

        # Verify added to session
        mock_session.add.assert_called_once_with(microphone)

    async def test_upsert_existing_microphone_preserves_unrelated_hardware(
        self, mock_session: AsyncMock, sample_device_info: DeviceInfo
    ) -> None:
        """Updates volatile hardware properties while preserving custom JSONB keys."""
        existing = Microphone(
            hardware_id="1234-5678-999",
            name="Teich",
            hardware={"custom_gain": 42, "alsa_card_index": 1},  # Old hardware state
            profile_slug="old_profile",  # pragma logic integration tested
        )

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = existing
        mock_session.execute.return_value = mock_result

        microphone = await upsert_microphone(sample_device_info, mock_session)

        # Returns the same tracked instance
        assert microphone is existing

        # Mutated properties
        assert microphone.connection_state == "connected"
        assert microphone.model == "UltraMic"
        assert microphone.last_seen_at is not None

        # The user's label and first sighting are not touched by a rescan
        assert microphone.name == "Teich"
        assert microphone.first_seen_at is None

        # Verify the volatile hardware mapping bugfix:
        # dict(existing.hardware) ensures JSONB flush changes, and custom field must remain.
        assert microphone.hardware["custom_gain"] == 42

        # New hardware state overrides old state
        assert microphone.hardware["alsa_card_index"] == 2
        assert microphone.hardware["alsa_device"] == "hw:2,0"

        # Session should implicitly track updates, so add is not called.
        mock_session.add.assert_not_called()

    async def test_upsert_existing_microphone_empty_hardware(
        self, mock_session: AsyncMock, sample_device_info: DeviceInfo
    ) -> None:
        """Handles edge case where existing hardware facts are None/empty."""
        existing = Microphone(
            hardware_id="1234-5678-999", hardware=None, profile_slug="old_profile"
        )

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = existing
        mock_session.execute.return_value = mock_result

        microphone = await upsert_microphone(sample_device_info, mock_session)

        # Hardware facts should be correctly bootstrapped
        assert microphone.hardware["alsa_card_index"] == 2
        assert microphone.hardware["usb_vendor_id"] == "1234"


# ---------------------------------------------------------------------------
# Identity collisions (K-02)
# ---------------------------------------------------------------------------
def _dummy_serial_device(card: int, vendor: str, product: str, bus: str) -> DeviceInfo:
    return DeviceInfo(
        alsa_card_index=card,
        alsa_device=f"hw:{card},0",
        alsa_name=f"USB Mic {product}",
        usb_vendor_id=vendor,
        usb_product_id=product,
        usb_serial="000000000000",
        usb_bus_path=bus,
    )


def _scan_session(*results: object) -> AsyncMock:
    """Session of one scan: pending rows in ``new``, ``execute`` returns ``results``."""
    session = AsyncMock()
    session.new = []
    session.dirty = []
    session.add = MagicMock(side_effect=session.new.append)
    session.execute.side_effect = list(results)
    return session


def _result(value: object) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


@pytest.fixture
def collision_log(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    from silvasonic.controller import microphone_repository

    monkeypatch.setattr(microphone_repository, "_reported_collisions", set())
    fake_log = MagicMock()
    monkeypatch.setattr(microphone_repository, "log", fake_log)
    return fake_log


@pytest.mark.asyncio
@pytest.mark.unit
class TestMicrophoneRepositoryCollisions:
    async def test_same_hardware_id_in_one_scan_adds_one_row(
        self, collision_log: MagicMock
    ) -> None:
        """(b) Two identical microphones with one dummy serial: the first keeps the row."""
        first = _dummy_serial_device(2, "0d8c", "0014", "1-1.2")
        second = _dummy_serial_device(3, "0d8c", "0014", "1-1.3")
        session = _scan_session(_result(None), _result(None))

        mic_first = await upsert_microphone(first, session)
        mic_second = await upsert_microphone(second, session)

        assert mic_second is mic_first
        session.add.assert_called_once_with(mic_first)
        assert mic_first.hardware["alsa_device"] == "hw:2,0"
        collision_log.warning.assert_called_once()

    async def test_same_hardware_id_on_stored_row_keeps_first_device(
        self, collision_log: MagicMock
    ) -> None:
        """(b) A stored row updated earlier in this scan is not overwritten."""
        stored = Microphone(hardware_id="0d8c-0014-000000000000", hardware={})
        session = _scan_session(_result(stored), _result(stored))
        session.dirty = [stored]

        mic = await upsert_microphone(_dummy_serial_device(3, "0d8c", "0014", "1-1.3"), session)

        assert mic is stored
        assert stored.hardware == {}
        collision_log.warning.assert_called_once()

    async def test_dummy_serial_of_other_model_is_rekeyed(self, collision_log: MagicMock) -> None:
        """(c) Two models with one dummy serial: the second stores its hardware id."""
        first = _dummy_serial_device(2, "0d8c", "0014", "1-1.2")
        second = _dummy_serial_device(3, "08bb", "2902", "1-1.3")
        # hardware_id lookup, serial lookup (free) / hardware_id lookup only:
        # the serial is found among the pending rows.
        session = _scan_session(_result(None), _result(None), _result(None))

        mic_first = await upsert_microphone(first, session)
        mic_second = await upsert_microphone(second, session)

        assert mic_first.serial_number == "000000000000"
        assert mic_second.serial_number == "08bb-2902-000000000000"
        assert session.add.call_count == 2

    async def test_dummy_serial_taken_by_stored_row_is_rekeyed(
        self, collision_log: MagicMock
    ) -> None:
        """(c) The serial of a stored microphone of another model is not reused."""
        session = _scan_session(_result(None), _result(1))

        mic = await upsert_microphone(_dummy_serial_device(3, "08bb", "2902", "1-1.3"), session)

        assert mic.serial_number == "08bb-2902-000000000000"
        session.add.assert_called_once_with(mic)

    async def test_collision_is_logged_once_per_device(self, collision_log: MagicMock) -> None:
        """The scan repeats every second; each collision is reported once."""
        device = _dummy_serial_device(3, "08bb", "2902", "1-1.3")
        for _ in range(3):
            session = _scan_session(_result(None), _result(1))
            await upsert_microphone(device, session)

        collision_log.warning.assert_called_once()

    async def test_dummy_serial_under_one_profile_gets_numbered_workspace(
        self, collision_log: MagicMock
    ) -> None:
        """(c) Two models with one dummy serial under generic_usb keep unique names."""
        from silvasonic.controller.workspace_names import generate_workspace_name

        first = _dummy_serial_device(2, "0d8c", "0014", "1-1.2")
        second = _dummy_serial_device(3, "08bb", "2902", "1-1.3")
        # first: hardware_id, serial, name; second: hardware_id, numbered name
        session = _scan_session(*(_result(None) for _ in range(5)))

        mic_first = await upsert_microphone(
            first, session, profile_slug="generic_usb", enrollment_state="enrolled"
        )
        # The reconciler stores the derived name after each upsert
        mic_first.workspace_name = generate_workspace_name("generic_usb", mic_first)
        mic_second = await upsert_microphone(
            second, session, profile_slug="generic_usb", enrollment_state="enrolled"
        )

        assert mic_first.workspace_name == "generic-usb-0000"
        assert mic_second.workspace_name == "generic-usb-0000-2"
        assert generate_workspace_name("generic_usb", mic_second) == "generic-usb-0000-2"

    async def test_workspace_name_held_by_stored_row_is_numbered(
        self, collision_log: MagicMock
    ) -> None:
        """A stored row holding the derived name (old hub name "p1d1") is not reused."""
        device = DeviceInfo(
            alsa_card_index=2,
            alsa_device="hw:2,0",
            alsa_name="USB Mic",
            usb_vendor_id="0d8c",
            usb_product_id="0014",
            usb_serial=None,
            usb_bus_path="1-1",
        )
        session = _scan_session(_result(None), _result("stored-id"), _result(None))

        mic = await upsert_microphone(
            device, session, profile_slug="generic_usb", enrollment_state="enrolled"
        )

        assert mic.workspace_name == "generic-usb-p1d1-2"
        collision_log.warning.assert_called_once()

    async def test_an_exhausted_numbering_is_logged_once(
        self, collision_log: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review L3: with -2 to -99 taken the row stays unclaimed, and says so."""
        from silvasonic.controller import microphone_repository

        monkeypatch.setattr(
            microphone_repository, "_workspace_name_taken", AsyncMock(return_value=True)
        )
        device = _dummy_serial_device(3, "08bb", "2902", "1-1.3")
        microphone = Microphone(hardware_id="08bb-2902-000000000000", profile_slug="generic_usb")
        microphone.hardware = {}

        for _ in range(2):  # the scan repeats every second
            await microphone_repository._claim_workspace_name(MagicMock(), microphone, device)

        assert microphone.workspace_name is None
        collision_log.warning.assert_called_once()
        assert collision_log.warning.call_args.args[0] == "device_scanner.workspace_name_exhausted"
