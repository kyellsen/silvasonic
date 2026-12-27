"""The network helper against a live NetworkManager in the station VM (ADR-0048, ADR-0059 step 1).

Everything else judges the helper against a stand-in on a private D-Bus. This case runs the
unit of the station image, hardening included, against the image's own NetworkManager and
wpa_supplicant. The air is simulated: ``mac80211_hwsim`` gives the guest four radios. One is
the station's, managed by NetworkManager; the other three are access points of the test, each
with a DHCP server:

- ``vm-alpha`` and ``vm-beta`` (WPA2 Personal) hand out an address and a router;
- ``vm-no-router`` hands out an address only.

``SILVASONIC_NETWORK_HELPER_BIN`` selects which program the guest unit runs:

- unset (default): the image's shipped Rust binary
  (``/opt/silvasonic/current/bin/silvasonic-network-helper``);
- ``python``: the checkout's Python helper (``services/network-helper/src`` over the image venv,
  with Python's ``MemoryHigh=96M`` / ``MemoryMax=128M`` limits, for D2 comparison);
- ``<path>``: another compiled executable copied into the guest.

After starting the unit, :meth:`_Station.prepare` checks ``/proc/<MainPID>/exe`` so a run never
silently judges a different program than requested.

Requires KVM and prepared slot rehearsal images (``just build-vm-slots``).
"""

from __future__ import annotations

import io
import json
import os
import tarfile
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm import (
    PreparedSlotRehearsal,
    SlotRehearsalVm,
    create_case_disk,
)

pytestmark = pytest.mark.vm

_REPO_ROOT = Path(__file__).resolve().parents[2]
_UNIT = "silvasonic-network-helper.service"
_UNIT_FILE = _REPO_ROOT / "deploy" / "native" / "stage2" / "systemd" / _UNIT
_GUEST_DIR = "/run/network-helper-vm"

_ALPHA = ("vm-alpha", "alpha-password-1")
_BETA = ("vm-beta", "beta-password-1")
_NO_ROUTER = ("vm-no-router", "no-router-password-1")
_WRONG_PASSWORDS = ("wrong-password-1", "wrong-password-2")

#: The limit of a trial in this case. A trial that has to fail by the limit waits this long.
_TRIAL_TIMEOUT_S = 25

#: Settings a person made outside Silvasonic. A new password must not lose them (ADR-0048 §2.3).
_FOREIGN_SETTINGS = {
    "connection.zone": "home",
    "connection.autoconnect-retries": "3",
    "ipv4.route-metric": "777",
    "ipv4.dns": "192.0.2.53",
    "ipv4.dns-search": "example.org",
    "ipv4.ignore-auto-dns": "yes",
    "ipv6.method": "disabled",
    "802-11-wireless.cloned-mac-address": "stable",
    "802-11-wireless.powersave": "disable",
}

_JOURNAL = (
    "journalctl -b --no-pager -o short-precise -u NetworkManager -u wpa_supplicant"
    f' -u {_UNIT} | grep -v \'"op": "status"\''
)

_CLIENT = """
import json, socket, sys
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
    s.settimeout(30)
    s.connect("/run/silvasonic-network-helper/network-helper.sock")
    s.sendall(sys.stdin.buffer.read())
    data = b""
    while not data.endswith(b"\\n"):
        part = s.recv(65536)
        if not part:
            break
        data += part
sys.stdout.write(data.decode("utf-8"))
"""

_AIR = r"""
set -eu
install -d /run/NetworkManager/conf.d /run/systemd/network
cat > /run/NetworkManager/conf.d/90-vm-air.conf <<'CONF'
[keyfile]
unmanaged-devices=interface-name:wlan1;interface-name:wlan2;interface-name:wlan3
CONF
nmcli general reload conf
modprobe mac80211_hwsim radios=4
i=1
while read -r ssid password frequency address router; do
  ap=wlan$i; i=$((i + 1))
  cat > "/run/$ap.conf" <<CONF
network={
  ssid="$ssid"
  mode=2
  frequency=$frequency
  key_mgmt=WPA-PSK
  proto=RSN
  pairwise=CCMP
  psk="$password"
}
CONF
  cat > "/run/systemd/network/10-$ap.network" <<CONF
[Match]
Name=$ap
[Network]
Address=$address/24
LinkLocalAddressing=no
IPv6AcceptRA=no
DHCPServer=yes
[DHCPServer]
PersistLeases=no
EmitDNS=no
EmitRouter=$router
CONF
  systemd-run --quiet --unit "vm-ap-$ap" wpa_supplicant -i "$ap" -D nl80211 -c "/run/$ap.conf"
done
systemctl restart systemd-networkd.service
"""


def _air_table() -> str:
    rows = (
        (*_ALPHA, "2412", "198.51.100.1", "yes"),
        (*_BETA, "2437", "203.0.113.1", "yes"),
        (*_NO_ROUTER, "2462", "192.0.2.1", "no"),
    )
    return "".join(" ".join(row) + "\n" for row in rows)


_IMAGE_RUST_BIN = "/opt/silvasonic/current/bin/silvasonic-network-helper"
_IMAGE_VENV_PYTHON = "/opt/silvasonic/current/venv/bin/python"


def _helper_sources() -> bytes:
    """Pack checkout Python helper and core schemas for ``SILVASONIC_NETWORK_HELPER_BIN=python``."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for src in ("services/network-helper/src", "packages/core/src"):
            for path in sorted((_REPO_ROOT / src).rglob("*.py")):
                tar.add(path, arcname=str(path.relative_to(_REPO_ROOT / src)))
    return buf.getvalue()


@dataclass(frozen=True)
class _HelperPlan:
    """Drop-in and executable expectation for one VM helper run."""

    mode: str
    dropin_lines: tuple[str, ...]
    expected_exe_path: str
    copy_python_sources: bool = False
    binary_path: Path | None = None


def _plan_helper_run(selection: str | None) -> _HelperPlan:
    """Resolve ``SILVASONIC_NETWORK_HELPER_BIN`` into its guest drop-in and expected exe."""
    dropin = [
        "[Service]",
        f"Environment=SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S={_TRIAL_TIMEOUT_S}",
    ]
    cleaned = (selection or "").strip()
    if not cleaned:
        return _HelperPlan(
            mode="image_rust",
            dropin_lines=tuple(dropin),
            expected_exe_path=_IMAGE_RUST_BIN,
        )
    if cleaned == "python":
        dropin += [
            "Environment=PYTHONUNBUFFERED=1",
            "Environment=PYTHONDONTWRITEBYTECODE=1",
            f"Environment=PYTHONPATH={_GUEST_DIR}/src",
            "MemoryHigh=96M",
            "MemoryMax=128M",
            "ExecStart=",
            f"ExecStart={_IMAGE_VENV_PYTHON} -m silvasonic.network_helper",
        ]
        return _HelperPlan(
            mode="checkout_python",
            dropin_lines=tuple(dropin),
            expected_exe_path=_IMAGE_VENV_PYTHON,
            copy_python_sources=True,
        )
    guest_bin = f"{_GUEST_DIR}/helper"
    dropin += ["ExecStart=", f"ExecStart={guest_bin}"]
    return _HelperPlan(
        mode="custom_binary",
        dropin_lines=tuple(dropin),
        expected_exe_path=guest_bin,
        binary_path=Path(cleaned),
    )


class _Station:
    """The helper in the guest, asked as the station user, and what NetworkManager says."""

    def __init__(self, vm: SlotRehearsalVm) -> None:
        self.vm = vm

    def sh(self, script: str, *, check: bool = True, input_text: str | None = None) -> str:
        """Run a shell script as root in the guest and return its output."""
        return self.vm.exec(["sh", "-c", script], check=check, input_text=input_text).stdout

    def prepare(self, tmp_path: Path) -> None:
        """Put the air, the program under test and its unit into the guest and start it."""
        # A file system of its own: nothing may be executed from /run itself.
        self.sh(f"install -d {_GUEST_DIR} && mount -t tmpfs -o mode=0755 tmpfs {_GUEST_DIR}")
        self.sh(f"cat > {_GUEST_DIR}/client.py", input_text=_CLIENT)
        self.sh(f"cat > {_GUEST_DIR}/air.sh", input_text=_AIR)
        self.sh(f"sh {_GUEST_DIR}/air.sh", input_text=_air_table())

        plan = _plan_helper_run(os.environ.get("SILVASONIC_NETWORK_HELPER_BIN"))
        if plan.binary_path is not None:
            self.vm.vm.copy_in(plan.binary_path, f"{_GUEST_DIR}/helper")
            self.sh(f"chmod 0755 {_GUEST_DIR}/helper")
        if plan.copy_python_sources:
            archive = tmp_path / "helper-src.tar.gz"
            archive.write_bytes(_helper_sources())
            self.vm.vm.copy_in(archive, f"{_GUEST_DIR}/src.tar.gz")
            self.sh(
                f"install -d {_GUEST_DIR}/src && tar -xzf {_GUEST_DIR}/src.tar.gz "
                f"-C {_GUEST_DIR}/src"
            )
        self.sh(f"install -d /run/systemd/system/{_UNIT}.d")
        self.sh(f"cat > /run/systemd/system/{_UNIT}", input_text=_UNIT_FILE.read_text("utf-8"))
        self.sh(
            f"cat > /run/systemd/system/{_UNIT}.d/90-vm.conf",
            input_text="\n".join(plan.dropin_lines) + "\n",
        )
        self.sh("touch /etc/silvasonic/network-helper.enabled; systemctl daemon-reload")
        self.sh(
            f"systemctl start {_UNIT} || {{ journalctl -b -u {_UNIT} --no-pager >&2; "
            f"findmnt -no OPTIONS /run >&2; exit 1; }}"
        )
        main_pid = self.sh(f"systemctl show -p MainPID --value {_UNIT}").strip()
        assert main_pid.isdigit() and int(main_pid) > 0, (
            f"{_UNIT} reported invalid MainPID {main_pid!r}"
        )
        actual_exe = self.sh(f"readlink -f /proc/{main_pid}/exe").strip()
        expected_exe = self.sh(f"readlink -f {plan.expected_exe_path}").strip()
        assert actual_exe == expected_exe, (
            f"{_UNIT} (PID {main_pid}) runs {actual_exe!r}, expected {plan.mode} "
            f"executable {expected_exe!r}"
        )

    def call(self, op: str, /, **args: Any) -> dict[str, Any]:
        """Send one request as the station user and return the whole answer."""
        request = json.dumps({"v": 1, "id": str(uuid.uuid4()), "op": op, "args": args})
        out = self.vm.exec(
            ["runuser", "-u", "silvasonic", "--", "python3", "-I", f"{_GUEST_DIR}/client.py"],
            input_text=request + "\n",
            check=True,
        ).stdout
        reply: dict[str, Any] = json.loads(out)
        return reply

    def ok(self, op: str, /, **args: Any) -> Any:
        """Send one request that has to succeed and return its result."""
        reply = self.call(op, **args)
        assert reply["ok"] is True, reply
        return reply["result"]

    def refused(self, op: str, /, **args: Any) -> str:
        """Send one request that has to be refused and return the code."""
        reply = self.call(op, **args)
        assert reply["ok"] is False, reply
        return str(reply["error"]["code"])

    def join(self, network: tuple[str, str], *, priority: int = 0) -> str:
        """Store a network, try it with success and return its id."""
        ssid, password = network
        known = self.ok("add_network", ssid=ssid, password=password, priority=priority)
        network_id = str(known["id"])
        self.ok("connect", network_id=network_id)
        self.expect_trial("connected", None)
        self.wait_for_link(network_id)
        return network_id

    def expect_trial(self, outcome: str, reason: str | None) -> dict[str, Any]:
        """Wait for the end of the trial and compare it."""
        trial = self.trial_end()
        assert (trial["outcome"], trial["reason"]) == (outcome, reason), trial
        return trial

    def known(self) -> set[str]:
        """Return the ids of the known networks."""
        return {net["id"] for net in self.ok("list_networks")["items"]}

    def trial_end(self, *, timeout: float = _TRIAL_TIMEOUT_S + 40) -> dict[str, Any]:
        """Wait until the running trial has an outcome."""
        deadline = time.monotonic() + timeout
        trial: dict[str, Any] = {}
        while time.monotonic() < deadline:
            trial = self.ok("status")["last_trial"]
            if trial["outcome"] != "running":
                return trial
            time.sleep(0.5)
        raise AssertionError(f"The trial is still running after {timeout} s: {trial}")

    def wait_for_link(self, network_id: str, *, timeout: float = 60.0) -> dict[str, Any]:
        """Wait until the station is in ``network_id``."""
        deadline = time.monotonic() + timeout
        link: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            link = self.ok("status")["wifi"]["link"]
            if link is not None and link["network_id"] == network_id:
                return link
            time.sleep(0.5)
        raise AssertionError(f"Not in {network_id} after {timeout} s: {link}")

    def visible(self, *ssids: str, timeout: float = 60.0) -> dict[str, dict[str, Any]]:
        """Scan until every one of ``ssids`` is in the answer."""
        deadline = time.monotonic() + timeout
        found: dict[str, dict[str, Any]] = {}
        while time.monotonic() < deadline:
            found = {net["ssid"]: net for net in self.ok("scan")["items"]}
            if set(ssids) <= set(found):
                return found
            time.sleep(1.0)
        raise AssertionError(f"Not all of {ssids} in reach after {timeout} s: {found}")

    def settings(self, network_id: str) -> dict[str, str]:
        """Return the stored settings of a profile as NetworkManager shows them, no secrets."""
        out = self.sh(f"nmcli --terse --escape no connection show uuid {network_id}")
        pairs = (line.split(":", 1) for line in out.splitlines() if ":" in line)
        return {key: value for key, value in pairs if key.split(".")[0].islower()}

    @staticmethod
    def changed(before: dict[str, str], after: dict[str, str]) -> dict[str, tuple[Any, Any]]:
        """Return what differs between two readings, but for the time of the last connection."""
        keys = (before.keys() | after.keys()) - {"connection.timestamp"}
        return {k: (before.get(k), after.get(k)) for k in keys if before.get(k) != after.get(k)}


@pytest.fixture
def station(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> Iterator[_Station]:
    """A booted station with the three access points around it and the helper running."""
    disk = create_case_disk(slot_rehearsal.base_disk, tmp_path / "network-helper.qcow2")
    vm = open_rehearsal_vm(disk, case_name="network-helper-live-nm")
    vm.start(boot_timeout=180.0, wait_systemd=True)
    booted = _Station(vm)
    booted.prepare(tmp_path)
    yield booted
    # The rig's own excerpt ends 400 lines back; what NetworkManager decided stands earlier.
    rep_call = getattr(request.node, "_vm_rep_call", None)
    if rep_call is not None and rep_call.failed:
        print(booted.sh(_JOURNAL, check=False))
        return
    journal = booted.sh(f"journalctl -b --no-pager -o cat -u {_UNIT}")
    for secret in (_ALPHA[1], _BETA[1], _NO_ROUTER[1], *_WRONG_PASSWORDS):
        assert secret not in journal
    usage = booted.sh(f"systemctl show {_UNIT} --property=NRestarts,MemoryPeak,CPUUsageNSec")
    print(f"{request.node.name}: {usage.split()}")
    vm.shutdown(timeout=60.0)


@pytest.mark.timeout(600)
def test_joins_a_network_and_switches_to_another(station: _Station) -> None:
    """A first network, a second one with a wrong password, then with the right one."""
    # Before anything is known: a radio, no link. The guest's cable is up, but QEMU's restricted
    # user network offers no router, so the station has no uplink.
    fresh = station.ok("status")
    assert fresh["uplink"] is None
    assert fresh["wifi"]["enabled"] is True
    assert fresh["wifi"]["link"] is None
    assert fresh["last_trial"] is None
    seen = station.visible(_ALPHA[0], _BETA[0], _NO_ROUTER[0])
    assert seen[_ALPHA[0]]["security"] == "personal"
    assert seen[_ALPHA[0]]["band"] == "2.4ghz"
    assert seen[_ALPHA[0]]["known"] is False

    alpha = station.join(_ALPHA, priority=10)
    link = station.wait_for_link(alpha)
    assert (link["ssid"], link["band"]) == (_ALPHA[0], "2.4ghz")
    uplink = station.ok("status")["uplink"]
    assert (uplink["type"], uplink["metered"]) == ("wifi", False)
    assert uplink["ipv4_address"].startswith("198.51.100.")

    beta = station.ok("add_network", ssid=_BETA[0], password=_WRONG_PASSWORDS[0])["id"]
    station.ok("connect", network_id=beta)
    assert station.refused("remove_network", network_id=beta) == "trial_running"
    station.expect_trial("rolled_back", "wrong_password")
    station.wait_for_link(alpha)

    station.ok("update_network", network_id=beta, password=_BETA[1])
    station.ok("connect", network_id=beta)
    station.expect_trial("connected", None)
    station.wait_for_link(beta)


@pytest.mark.timeout(600)
def test_an_address_without_a_router_is_no_connection(station: _Station) -> None:
    """The trial waits for a route and rolls back at its limit (ADR-0048 §2.4)."""
    alpha = station.join(_ALPHA)
    bare = station.ok("add_network", ssid=_NO_ROUTER[0], password=_NO_ROUTER[1])["id"]
    station.ok("connect", network_id=bare)
    station.expect_trial("rolled_back", "timeout")
    station.wait_for_link(alpha)


@pytest.mark.timeout(600)
def test_a_new_password_changes_nothing_else_of_the_network(station: _Station) -> None:
    """Settings made outside Silvasonic survive a wrong and a right new password."""
    beta = station.join(_BETA)
    station.sh(
        f"nmcli connection modify uuid {beta} "
        + " ".join(f"{key} {value}" for key, value in _FOREIGN_SETTINGS.items())
    )
    station.sh(f"nmcli connection up uuid {beta}")
    before = station.settings(beta)
    assert _FOREIGN_SETTINGS.items() <= before.items()

    station.ok("update_network", network_id=beta, password=_WRONG_PASSWORDS[1])
    station.expect_trial("rolled_back", "wrong_password")
    station.wait_for_link(beta)
    assert station.known() == {beta}
    assert station.changed(before, station.settings(beta)) == {}

    station.ok("update_network", network_id=beta, password=_BETA[1])
    trial = station.expect_trial("connected", None)
    renewed = trial["network_id"]
    assert renewed != beta
    assert trial["replaces_network_id"] == beta
    station.wait_for_link(renewed)
    assert station.known() == {renewed}
    assert station.changed(before, station.settings(renewed)).keys() == {"connection.uuid"}


@pytest.mark.timeout(600)
def test_comes_back_to_a_network_edited_while_in_use(station: _Station) -> None:
    """The way back is the profile as it is stored now, not as it was when it was activated.

    NetworkManager restores what was active with the settings of that activation, and then
    refuses its own restored connection: "The connection was modified since activation". With
    one known network the station would stay offline.
    """
    alpha = station.join(_ALPHA)
    station.ok("update_network", network_id=alpha, priority=7)
    beta = station.ok("add_network", ssid=_BETA[0], password=_WRONG_PASSWORDS[0])["id"]
    station.ok("connect", network_id=beta)
    station.expect_trial("rolled_back", "wrong_password")
    station.wait_for_link(alpha)
    assert station.settings(alpha)["connection.autoconnect-priority"] == "7"


@pytest.mark.timeout(600)
def test_a_killed_helper_costs_no_network(station: _Station) -> None:
    """NetworkManager goes back by itself; the next start of the helper reports it."""
    alpha = station.join(_ALPHA)
    bare = station.ok("add_network", ssid=_NO_ROUTER[0], password=_NO_ROUTER[1])["id"]
    station.ok("connect", network_id=bare)
    station.sh(f"systemctl kill --signal=KILL {_UNIT}")
    station.sh(f"until systemctl is-active -q {_UNIT}; do sleep 0.2; done")
    assert station.trial_end()["outcome"] == "rolled_back"
    station.wait_for_link(alpha)
    assert station.known() == {alpha, bare}

    # With the cable up, forgetting the network in use and switching the radio need no confirm.
    station.ok("remove_network", network_id=alpha)
    assert station.known() == {bare}
    assert station.ok("update_wifi", enabled=False)["enabled"] is False
    assert station.ok("update_wifi", enabled=True)["enabled"] is True
