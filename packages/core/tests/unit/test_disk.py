"""Disk use as a share of the space the services can write."""

from types import SimpleNamespace

import pytest
from silvasonic.core.disk import used_percent, writable_bytes


@pytest.mark.unit
class TestUsedPercent:
    """``used / (used + free)``: root's reserve is no space for the services."""

    def test_reserve_left_out(self) -> None:
        """5 % reserved: half the disk used is more than half of what can be written."""
        usage = SimpleNamespace(total=1000, used=500, free=450)
        assert writable_bytes(usage) == 950
        assert used_percent(usage) == pytest.approx(52.63, abs=0.01)

    def test_without_reserve_equals_total(self) -> None:
        """A filesystem without a reserve (btrfs, tmpfs) gives ``used / total``."""
        usage = SimpleNamespace(total=1000, used=500, free=500)
        assert used_percent(usage) == 50.0

    def test_full_for_the_services_is_100(self) -> None:
        """No free byte left: 100 %, although root's reserve is still empty."""
        usage = SimpleNamespace(total=1000, used=950, free=0)
        assert used_percent(usage) == 100.0

    def test_filesystem_of_no_size(self) -> None:
        """Nothing to divide by: 0.0 instead of an error."""
        assert used_percent(SimpleNamespace(total=0, used=0, free=0)) == 0.0
