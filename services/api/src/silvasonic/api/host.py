"""What the station's computer uses right now: CPU, memory, temperature, uptime.

A rootless container sees the host's ``/proc/stat``, ``/proc/meminfo`` and
``/sys/class/thermal``, so the API measures the station itself instead of
asking another service.  Every reading is cheap (a few file reads) and none
fails a request: what cannot be read is ``None`` or ``0``.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import psutil
from silvasonic.core.schemas import api as v1

#: The SoC sensor of a Raspberry Pi (``cpu-thermal``); the first zone elsewhere.
DEFAULT_THERMAL_ZONE = Path("/sys/class/thermal/thermal_zone0/temp")

#: CPU use is measured over at least this many seconds; a request sooner
#: gets the last value instead of the noise of a few milliseconds.
CPU_MIN_WINDOW_S = 1.0


class HostProbe:
    """Measures the computer the API runs on."""

    def __init__(self, thermal_zone: Path = DEFAULT_THERMAL_ZONE) -> None:
        """Prime the CPU counter: psutil's first reading of it is meaningless."""
        self._thermal_zone = thermal_zone
        self._lock = threading.Lock()
        psutil.cpu_percent(interval=None)
        self._cpu_at = time.monotonic()
        self._cpu_percent = 0.0

    def cpu_percent(self) -> float:
        """System-wide CPU use since the previous reading, in percent."""
        with self._lock:
            now = time.monotonic()
            if now - self._cpu_at >= CPU_MIN_WINDOW_S:
                self._cpu_percent = round(psutil.cpu_percent(interval=None), 1)
                self._cpu_at = now
            return self._cpu_percent

    def temperature_c(self) -> float | None:
        """The SoC temperature, or ``None`` where there is no such sensor."""
        try:
            millidegrees = int(self._thermal_zone.read_text().strip())
        except OSError, ValueError:
            return None
        return round(millidegrees / 1000, 1)

    def resources(self) -> v1.StationResources:
        """CPU, memory and temperature of the station."""
        memory = psutil.virtual_memory()
        return v1.StationResources(
            cpu_percent=self.cpu_percent(),
            cpu_count=psutil.cpu_count(logical=True) or 1,
            memory_total_bytes=memory.total,
            # What programs hold: the page cache is free for the asking.
            memory_used_bytes=memory.total - memory.available,
            temperature_c=self.temperature_c(),
        )

    @staticmethod
    def uptime_s() -> int | None:
        """Seconds since the station's computer booted, or ``None`` if unreadable."""
        try:
            return max(int(time.time() - psutil.boot_time()), 0)
        except OSError, psutil.Error:
            return None
