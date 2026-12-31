"""Black-box integration suite for silvasonic-network-helper (ADR-0048, ADR-0059 §2.1).

Drives the network helper strictly as an external process over its Unix domain
socket, environment variables, on-disk files, signals, ``NOTIFY_SOCKET``, and a
private ``dbus-daemon`` running a NetworkManager 1.52 stand-in.  The executable
is selectable via ``SILVASONIC_NETWORK_HELPER_BIN`` (defaulting to the Python
module).  Nothing in this suite imports ``silvasonic.network_helper``.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from silvasonic.api.network_helper import NetworkHelper
from silvasonic.apikit.problems import ApiError
from silvasonic.core.schemas import network

from ._harness import (
    HELPER_BIN_ENV,
    REPO_ROOT,
    HelperProcess,
    build_case_request_bytes,
    load_golden,
    load_wire_vectors,
    make_short_clone_dir,
    remove_tree,
    require_rust_network_helper_binary,
)
from ._nm_standin import (
    NM_802_11_AP_FLAGS_PRIVACY,
    NM_802_11_AP_SEC_KEY_MGMT_802_1X,
    NM_802_11_AP_SEC_KEY_MGMT_PSK,
    NM_802_11_AP_SEC_KEY_MGMT_SAE,
    NM_ACTIVE_CONN_IFACE,
    NM_BUS_NAME,
    NM_CHECKPOINT_FLAG_DELETE_NEW_CONNECTIONS,
    NM_CHECKPOINT_IFACE,
    NM_DEVICE_IFACE,
    NM_DEVICE_STATE_ACTIVATED,
    NM_DEVICE_STATE_REASON_DHCP_ERROR,
    NM_DEVICE_STATE_REASON_DHCP_FAILED,
    NM_DEVICE_STATE_REASON_DHCP_START_FAILED,
    NM_DEVICE_STATE_REASON_IP_CONFIG_UNAVAILABLE,
    NM_DEVICE_STATE_REASON_NO_SECRETS,
    NM_DEVICE_STATE_REASON_SSID_NOT_FOUND,
    NM_DEVICE_STATE_REASON_SUPPLICANT_DISCONNECT,
    NM_IP4_CONFIG_IFACE,
    NM_METERED_GUESS_NO,
    NM_METERED_GUESS_YES,
    NM_METERED_NO,
    NM_METERED_UNKNOWN,
    NM_METERED_YES,
    NM_SETTINGS_IFACE,
    NM_SETTINGS_PATH,
    ActivationPlan,
    NetworkManagerStandin,
    PrivateDBusDaemon,
    is_ci,
    load_dbus_fast,
    require_dbus_daemon,
)

_WIRE_VECTORS = load_wire_vectors()
_HELPER_CASES: list[dict[str, Any]] = _WIRE_VECTORS["helper_cases"]
_OPERATOR_CASES: list[dict[str, Any]] = _WIRE_VECTORS["operator_cases"]


async def _poll_trial_finished(
    helper: HelperProcess,
    *,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Poll ``status`` over the Unix socket until ``last_trial.outcome != 'running'``.

    A short trial timeout also caps each D-Bus call of the helper (1 s in most
    of these tests). On a busy machine a call can miss that, and the helper
    then says that NetworkManager does not answer: ask again until the
    deadline. Any other error fails at once.
    """
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        reply = await helper.call_op("status")
        if not reply["ok"] and reply["error"]["code"] == "networkmanager_unavailable":
            await asyncio.sleep(0.05)
            continue
        assert reply["ok"] is True, reply
        trial = reply["result"]["last_trial"]
        if trial is not None and trial["outcome"] != "running":
            return dict(trial)
        await asyncio.sleep(0.05)
    raise AssertionError(f"Trial did not finish within {timeout_s}s")


@pytest.fixture
async def private_bus() -> AsyncIterator[tuple[Path, PrivateDBusDaemon]]:
    """Run an isolated ``dbus-daemon`` inside this clone's ``.tmp/``."""
    work_dir = make_short_clone_dir("nh-bb-")
    daemon = PrivateDBusDaemon(work_dir)
    try:
        daemon.start()
        yield work_dir, daemon
    finally:
        daemon.stop()
        remove_tree(work_dir)


@pytest.fixture
async def nm_env(
    private_bus: tuple[Path, PrivateDBusDaemon],
) -> AsyncIterator[tuple[Path, PrivateDBusDaemon, NetworkManagerStandin]]:
    """Start the NetworkManager 1.52 stand-in on the private bus."""
    work_dir, daemon = private_bus
    standin = NetworkManagerStandin(daemon.address)
    await standin.start()
    try:
        yield work_dir, daemon, standin
    finally:
        await standin.stop()


# --- R4: Boundary & binary-parameter checks --------------------------------------


@pytest.mark.integration
class TestBlackboxBoundary:
    """Suite imports nothing from silvasonic.network_helper and honours HELPER_BIN_ENV."""

    def test_blackbox_suite_imports_nothing_from_network_helper(self) -> None:
        integration_dir = Path(__file__).resolve().parent
        checked = sorted(integration_dir.glob("*.py"))
        assert len(checked) >= 4
        violations: list[str] = []
        for path in checked:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "silvasonic.network_helper" or alias.name.startswith(
                            "silvasonic.network_helper."
                        ):
                            violations.append(f"{path.name}:{node.lineno}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == "silvasonic.network_helper" or mod.startswith(
                        "silvasonic.network_helper."
                    ):
                        violations.append(f"{path.name}:{node.lineno}: from {mod} import ...")
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "import_module"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and "network_helper" in node.args[0].value
                ):
                    violations.append(
                        f"{path.name}:{node.lineno}: import_module({node.args[0].value!r})"
                    )
        assert violations == [], "Black-box integration tests imported helper internals:\n" + (
            "\n".join(violations)
        )

    async def test_helper_bin_env_overrides_launched_program(
        self,
        monkeypatch: pytest.MonkeyPatch,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        work_dir, daemon, _standin = nm_env
        marker = work_dir / "wrapper-invoked.txt"
        wrapper = work_dir / "custom-helper.sh"
        wrapper.write_text(
            f"#!/usr/bin/env bash\n"
            f"printf 'invoked\\n' > {marker}\n"
            f"exec {sys.executable} -m silvasonic.network_helper\n",
            encoding="utf-8",
        )
        os.chmod(wrapper, 0o755)
        monkeypatch.setenv(HELPER_BIN_ENV, str(wrapper))

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            reply = await helper.call_op("status")
            assert reply["ok"] is True
            assert marker.read_text(encoding="utf-8").strip() == "invoked"
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    def test_missing_rust_binary_skips_locally_and_fails_in_ci(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.delenv(HELPER_BIN_ENV, raising=False)
        monkeypatch.delenv("SILVASONIC_REQUIRE_NATIVE_TOOLS", raising=False)
        monkeypatch.delenv("SILVASONIC_BUILT_SERVICES", raising=False)
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.setattr(shutil, "which", lambda _name: None)

        with pytest.raises(
            pytest.skip.Exception, match=r"cargo build -p silvasonic-network-helper"
        ):
            require_rust_network_helper_binary(repo_root=tmp_path)

        for env_key, env_val in (
            ("SILVASONIC_REQUIRE_NATIVE_TOOLS", "1"),
            ("SILVASONIC_BUILT_SERVICES", "api"),
            ("CI", "true"),
        ):
            monkeypatch.delenv("SILVASONIC_REQUIRE_NATIVE_TOOLS", raising=False)
            monkeypatch.delenv("SILVASONIC_BUILT_SERVICES", raising=False)
            monkeypatch.delenv("CI", raising=False)
            monkeypatch.setenv(env_key, env_val)
            with pytest.raises(
                pytest.fail.Exception, match=r"cargo build -p silvasonic-network-helper"
            ):
                require_rust_network_helper_binary(repo_root=tmp_path)

    def test_invalid_rust_binary_override_fails_instead_of_falling_back(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """L3: an explicit SILVASONIC_NETWORK_HELPER_BIN that is missing/non-exec must fail."""
        debug_bin = tmp_path / "target" / "debug" / "silvasonic-network-helper"
        debug_bin.parent.mkdir(parents=True)
        debug_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        debug_bin.chmod(0o755)

        monkeypatch.delenv("SILVASONIC_REQUIRE_NATIVE_TOOLS", raising=False)
        monkeypatch.delenv("SILVASONIC_BUILT_SERVICES", raising=False)
        monkeypatch.delenv("CI", raising=False)

        missing = tmp_path / "target" / "relase" / "silvasonic-network-helper"
        monkeypatch.setenv(HELPER_BIN_ENV, str(missing))
        with pytest.raises(pytest.fail.Exception) as exc_info:
            require_rust_network_helper_binary(repo_root=tmp_path)
        assert HELPER_BIN_ENV in str(exc_info.value)
        assert str(missing) in str(exc_info.value)

        non_exec = tmp_path / "not-executable"
        non_exec.write_text("plain", encoding="utf-8")
        non_exec.chmod(0o644)
        monkeypatch.setenv(HELPER_BIN_ENV, str(non_exec))
        with pytest.raises(pytest.fail.Exception) as exc_info_2:
            require_rust_network_helper_binary(repo_root=tmp_path)
        assert HELPER_BIN_ENV in str(exc_info_2.value)
        assert str(non_exec) in str(exc_info_2.value)

    def test_rust_binary_version_flag_prints_release_id_without_env_or_bus(
        self,
        tmp_path: Path,
    ) -> None:
        """R1: --version prints 'silvasonic-network-helper <release id>' and exits 0 cleanly."""
        rust_bin = require_rust_network_helper_binary()
        socket_path = tmp_path / "missing-parent" / "network-helper.sock"
        state_path = tmp_path / "last_trial.json"
        poisoned_env = {
            "SILVASONIC_DEVELOPMENT_MODE": "false",
            "SILVASONIC_NETWORK_HELPER_SOCKET": str(socket_path),
            "SILVASONIC_NETWORK_HELPER_SOCKET_MODE": "not-octal",
            "SILVASONIC_NETWORK_HELPER_SOCKET_GROUP": "no_such_group_xyz",
            "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS": "no_such_user_xyz",
            "SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS": "bogus",
            "SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "0",
            "SILVASONIC_NETWORK_HELPER_STATE_PATH": str(state_path),
            "DBUS_SYSTEM_BUS_ADDRESS": "unix:path=/nonexistent/dbus/bus",
            "NOTIFY_SOCKET": "/nonexistent/systemd/notify",
        }
        proc = subprocess.run(
            [str(rust_bin), "--version"],
            env=poisoned_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
        assert proc.stderr == "", f"unexpected stderr: {proc.stderr!r}"
        assert re.fullmatch(r"silvasonic-network-helper \S+\n", proc.stdout), (
            f"unexpected --version output: {proc.stdout!r}"
        )
        assert not socket_path.exists()
        assert not state_path.exists()


# --- R5: Private bus isolation, strict NM 1.52 signatures, missing dbus-daemon ---


@pytest.mark.integration
class TestPrivateBusAndStandin:
    """Proves private bus isolation, strict NM 1.52 type checks, and skip/CI-fail rules."""

    @pytest.mark.usefixtures("helper_cmd")
    async def test_never_reaches_host_system_bus(
        self,
        private_bus: tuple[Path, PrivateDBusDaemon],
    ) -> None:
        work_dir, daemon = private_bus
        assert daemon.address.startswith(f"unix:path={REPO_ROOT / '.tmp'}")
        assert "/run/dbus" not in daemon.address
        assert "/var/run/dbus" not in daemon.address

        # Verify the private bus responds to org.freedesktop.DBus.GetId directly.
        _dbus_fast, dbus_aio, _dbus_service, _dbus_errors = load_dbus_fast()
        probe_bus = await dbus_aio.MessageBus(bus_address=daemon.address).connect()
        try:
            intro = await probe_bus.introspect("org.freedesktop.DBus", "/org/freedesktop/DBus")
            dbus_proxy = probe_bus.get_proxy_object(
                "org.freedesktop.DBus", "/org/freedesktop/DBus", intro
            )
            bus_id = await dbus_proxy.get_interface("org.freedesktop.DBus").call_get_id()
            assert isinstance(bus_id, str) and len(bus_id) == 32
            assert daemon.guid != ""
        finally:
            probe_bus.disconnect()

        # Without the stand-in on the private bus, helper must report unavailable
        # (never falling back to any NetworkManager on the host's real system bus).
        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            absent = await helper.call_op("status")
            assert absent["ok"] is False
            assert absent["error"]["code"] == "networkmanager_unavailable"

            # Start stand-in with one synthetic marker SSID; helper sees ONLY it.
            standin = NetworkManagerStandin(daemon.address)
            marker_id = standin.seed_wifi_profile(ssid="silvasonic-private-bus-probe")
            await standin.start()
            try:
                listed = await helper.call_op("list_networks")
                assert listed["ok"] is True
                assert [item["id"] for item in listed["result"]["items"]] == [marker_id]
                assert [item["ssid"] for item in listed["result"]["items"]] == [
                    "silvasonic-private-bus-probe"
                ]
            finally:
                await standin.stop()
        finally:
            await helper.stop()

    async def test_standin_rejects_wrong_dbus_variant_signatures(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        _work_dir, daemon, _standin = nm_env
        dbus_fast, dbus_aio, _dbus_service, dbus_errors = load_dbus_fast()
        variant = dbus_fast.Variant

        bus = await dbus_aio.MessageBus(bus_address=daemon.address).connect()
        try:
            intro = await bus.introspect(NM_BUS_NAME, NM_SETTINGS_PATH)
            proxy = bus.get_proxy_object(NM_BUS_NAME, NM_SETTINGS_PATH, intro)
            settings_iface = proxy.get_interface(NM_SETTINGS_IFACE)

            def base_settings() -> dict[str, dict[str, Any]]:
                return {
                    "connection": {
                        "id": variant("s", "sig-test"),
                        "uuid": variant("s", str(uuid.uuid4())),
                        "type": variant("s", "802-11-wireless"),
                        "autoconnect": variant("b", True),
                        "autoconnect-priority": variant("i", 5),
                    },
                    "802-11-wireless": {
                        "ssid": variant("ay", b"sig-test"),
                        "mode": variant("s", "infrastructure"),
                        "hidden": variant("b", False),
                    },
                    "802-11-wireless-security": {
                        "key-mgmt": variant("s", "wpa-psk"),
                        "psk": variant("s", "example-pass-123"),
                        "psk-flags": variant("u", 0),
                    },
                }

            # Wrong psk-flags signature: 'i' instead of 'u'
            bad_psk_flags = base_settings()
            bad_psk_flags["802-11-wireless-security"]["psk-flags"] = variant("i", 0)
            with pytest.raises(dbus_errors.DBusError) as exc1:
                await settings_iface.call_add_connection(bad_psk_flags)
            assert exc1.value.type == "org.freedesktop.NetworkManager.Settings.InvalidProperty"

            # Wrong ssid signature: 's' instead of 'ay'
            bad_ssid = base_settings()
            bad_ssid["802-11-wireless"]["ssid"] = variant("s", "sig-test")
            with pytest.raises(dbus_errors.DBusError) as exc2:
                await settings_iface.call_add_connection(bad_ssid)
            assert exc2.value.type == "org.freedesktop.NetworkManager.Settings.InvalidProperty"

            # Wrong autoconnect-priority signature: 'u' instead of 'i'
            bad_prio = base_settings()
            bad_prio["connection"]["autoconnect-priority"] = variant("u", 5)
            with pytest.raises(dbus_errors.DBusError) as exc3:
                await settings_iface.call_add_connection(bad_prio)
            assert exc3.value.type == "org.freedesktop.NetworkManager.Settings.InvalidProperty"

            # Unlisted / misspelt property key must be rejected, not silently accepted (F5)
            unknown_prop = base_settings()
            unknown_prop["ipv4"] = {"dns-typo": variant("s", "192.0.2.1")}
            with pytest.raises(dbus_errors.DBusError) as exc4:
                await settings_iface.call_add_connection(unknown_prop)
            assert exc4.value.type == "org.freedesktop.NetworkManager.Settings.InvalidProperty"

            # NM 1.52: string MAC assignment is assigned-mac-address (s), not cloned-mac-address
            bad_cloned_mac = base_settings()
            bad_cloned_mac["802-11-wireless"]["cloned-mac-address"] = variant("s", "preserve")
            with pytest.raises(dbus_errors.DBusError) as exc5:
                await settings_iface.call_add_connection(bad_cloned_mac)
            assert exc5.value.type == "org.freedesktop.NetworkManager.Settings.InvalidProperty"

            good_assigned_mac = base_settings()
            good_assigned_mac["802-11-wireless"]["assigned-mac-address"] = variant("s", "preserve")
            added_path = await settings_iface.call_add_connection(good_assigned_mac)
            assert added_path.startswith("/org/freedesktop/NetworkManager/Settings/")
        finally:
            bus.disconnect()

    def test_missing_dbus_daemon_skips_locally_and_fails_in_ci(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(shutil, "which", lambda _name: None)

        monkeypatch.delenv("CI", raising=False)
        with pytest.raises(pytest.skip.Exception):
            require_dbus_daemon()

        monkeypatch.setenv("CI", "true")
        with pytest.raises(pytest.fail.Exception):
            require_dbus_daemon()

    def test_missing_dbus_fast_fails_instead_of_skipping(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.setitem(sys.modules, "dbus_fast", None)
        with pytest.raises(pytest.fail.Exception):
            load_dbus_fast()

    def test_missing_supplementary_group_skips_locally_and_fails_in_ci(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(os, "getgroups", lambda: [os.getgid()])

        monkeypatch.delenv("CI", raising=False)
        with pytest.raises(pytest.skip.Exception):
            _pick_non_primary_supplementary_gid(tmp_path)

        monkeypatch.setenv("CI", "true")
        with pytest.raises(pytest.fail.Exception):
            _pick_non_primary_supplementary_gid(tmp_path)


def _pick_non_primary_supplementary_gid(work_dir: Path) -> int:
    """Return a supplementary GID != primary GID that this process can ``chgrp`` to.

    Skips locally when no usable supplementary group exists (for example inside
    a single-GID user namespace where extra groups map to overflowgid 65534);
    fails unconditionally in CI (``CI=true``) just like ``require_dbus_daemon``.
    """
    primary = os.getgid()
    probe = work_dir / ".gid-probe"
    probe.write_text("", encoding="utf-8")
    try:
        for gid in dict.fromkeys(os.getgroups()):
            if gid == primary:
                continue
            try:
                os.chown(probe, -1, gid, follow_symlinks=False)
                if os.lstat(probe).st_gid == gid:
                    return gid
            except OSError:
                continue
    finally:
        probe.unlink(missing_ok=True)
    if is_ci():
        pytest.fail(
            f"No usable non-primary supplementary group in CI (gid={primary}, "
            f"groups={os.getgroups()})"
        )
    pytest.skip(
        f"No usable non-primary supplementary group available (gid={primary}, "
        f"groups={os.getgroups()})"
    )


def _snapshot_standin_profiles(
    standin: NetworkManagerStandin,
) -> set[tuple[str, str, int, bool, str | None]]:
    """Snapshot stored Wi-Fi/non-Wi-Fi profiles for mutation-freedom assertions."""
    snap: set[tuple[str, str, int, bool, str | None]] = set()
    for rec in standin.state.profiles.values():
        conn = rec.settings.get("connection", {})
        wireless = rec.settings.get("802-11-wireless", {})
        prio_var = conn.get("autoconnect-priority")
        hidden_var = wireless.get("hidden")
        id_var = conn.get("id")
        snap.add(
            (
                rec.uuid,
                str(id_var.value) if id_var is not None else "",
                int(prio_var.value) if prio_var is not None else 0,
                bool(hidden_var.value) if hidden_var is not None else False,
                rec.psk,
            )
        )
    return snap


def _build_variant_from_spec(spec: Any, variant_cls: Any) -> Any:
    """Materialize language-neutral ``{"sig": ..., "value": ...}`` objects into D-Bus Variants."""
    if isinstance(spec, dict) and set(spec.keys()) == {"sig", "value"}:
        sig = str(spec["sig"])
        val = _build_variant_from_spec(spec["value"], variant_cls)
        if sig == "ay" and isinstance(val, str):
            val = val.encode("utf-8")
        return variant_cls(sig, val)
    if isinstance(spec, list):
        return [_build_variant_from_spec(item, variant_cls) for item in spec]
    if isinstance(spec, dict):
        return {k: _build_variant_from_spec(v, variant_cls) for k, v in spec.items()}
    return spec


def _apply_given_state(
    standin: NetworkManagerStandin,
    given: dict[str, Any],
    state_dir: Path,
) -> None:
    """Apply a language-neutral ``given`` fixture block onto the D-Bus stand-in."""
    if "ethernet_up" in given:
        standin.state.ethernet_up = bool(given["ethernet_up"])
    if "ethernet_metered" in given:
        standin.state.ethernet_metered = int(given["ethernet_metered"])
    if "wifi_metered" in given:
        standin.state.wifi_metered = int(given["wifi_metered"])
    if "wifi_has_default_route" in given:
        standin.state.wifi_has_default_route = bool(given["wifi_has_default_route"])
    if "wireless_enabled" in given:
        standin.state.wireless_enabled = bool(given["wireless_enabled"])
    if "fail_scan" in given:
        standin.state.fail_scan = bool(given["fail_scan"])
    if "fail_add_connection" in given:
        standin.state.fail_add_connection = bool(given["fail_add_connection"])
    if "fail_activate_call" in given:
        standin.state.fail_activate_call = bool(given["fail_activate_call"])
    if "country" in given and given["country"] is not None:
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "wifi-country").write_text(f"{given['country']}\n", encoding="utf-8")

    dbus_fast, _aio, _svc, _err = load_dbus_fast()
    variant_cls = dbus_fast.Variant

    for prof in given.get("profiles", ()):
        conn_type = prof.get("type", "802-11-wireless")
        mode = prof.get("mode", "infrastructure")
        if conn_type == "802-11-wireless" and mode in ("", "infrastructure"):
            extra_raw = prof.get("extra_settings")
            extra_settings = (
                {
                    sec: {k: _build_variant_from_spec(v, variant_cls) for k, v in sec_vals.items()}
                    for sec, sec_vals in extra_raw.items()
                }
                if isinstance(extra_raw, dict)
                else None
            )
            standin.seed_wifi_profile(
                profile_uuid=prof.get("uuid"),
                ssid=prof["ssid"],
                password=prof.get("password"),
                hidden=bool(prof.get("hidden", False)),
                priority=int(prof.get("priority", 0)),
                timestamp=int(prof.get("timestamp", 0)),
                autoconnect=bool(prof.get("autoconnect", True)),
                active=bool(prof.get("active", False)),
                activating=bool(prof.get("activating", False)),
                extra_settings=extra_settings,
            )
        else:
            standin.seed_non_wifi_profile(
                profile_uuid=prof["uuid"],
                connection_type=conn_type,
                mode=mode,
                ssid=prof.get("ssid", ""),
            )

    for ap in given.get("access_points", ()):
        sec = ap.get("security", "open")
        flags = 0 if sec == "open" else NM_802_11_AP_FLAGS_PRIVACY
        wpa_flags = NM_802_11_AP_SEC_KEY_MGMT_PSK if sec == "personal" else 0
        rsn_flags = {
            "enterprise": NM_802_11_AP_SEC_KEY_MGMT_802_1X,
            "personal_sae": NM_802_11_AP_SEC_KEY_MGMT_SAE,
        }.get(sec, 0)
        ssid_bytes = (
            bytes.fromhex(str(ap["ssid_hex"]))
            if "ssid_hex" in ap
            else str(ap["ssid"]).encode("utf-8")
        )
        standin.seed_access_point(
            ssid=ssid_bytes,
            strength=int(ap["strength"]),
            frequency=int(ap.get("frequency", 5180)),
            flags=flags,
            wpa_flags=wpa_flags,
            rsn_flags=rsn_flags,
            active=bool(ap.get("active", False)),
        )

    for _ in range(int(given.get("vanished_access_points", 0))):
        standin.seed_vanished_access_point()
    for _ in range(int(given.get("vanished_active_connections", 0))):
        standin.seed_vanished_active_connection()
    for _ in range(int(given.get("vanished_profiles", 0))):
        standin.seed_vanished_profile()
    for idx in range(int(given.get("generated_profiles_count", 0))):
        standin.seed_wifi_profile(
            ssid=f"generated-net-{idx:04d}",
            password="example-password",
            priority=idx % 100,
        )

    if "next_activation" in given:
        na = given["next_activation"]
        standin.state.next_activation = ActivationPlan(
            succeed=bool(na.get("succeed", True)),
            delay_s=float(na.get("delay_s", 0.05)),
            fail_reason=int(na.get("fail_reason", NM_DEVICE_STATE_REASON_NO_SECRETS)),
            hang=bool(na.get("hang", False)),
            ipv4_address=str(na.get("ipv4_address", "192.0.2.55")),
            has_default_route=bool(na.get("has_default_route", True)),
            gateway=str(na["gateway"]) if "gateway" in na else None,
        )


# --- R3: Language-neutral wire & operator cases through the live process ---------


@pytest.mark.integration
class TestWireVectorsThroughProcess:
    """Every helper_case and operator_case in wire_vectors.json passes against the live binary."""

    def test_wire_vectors_cover_all_operations_and_error_codes(self) -> None:
        rules = {c["rule"] for c in _HELPER_CASES} | {c["rule"] for c in _OPERATOR_CASES}
        expected_op_rules = {
            "ops.update_wifi",
            "ops.scan",
            "ops.list_networks",
            "ops.add_network",
            "ops.update_network",
            "ops.remove_network",
            "ops.connect",
        }
        assert expected_op_rules <= rules
        error_codes = {
            c["response_shape"]["error"]["code"]
            for c in _HELPER_CASES
            if "response_shape" in c and "error" in c["response_shape"]
        }
        assert error_codes == {
            "last_uplink",
            "trial_running",
            "not_found",
            "invalid",
            "networkmanager_unavailable",
            "unsupported_version",
            "unsupported_operation",
            "internal",
        }

    @pytest.mark.usefixtures("helper_cmd")
    @pytest.mark.parametrize("case", _HELPER_CASES, ids=lambda c: c["name"])
    async def test_helper_wire_case(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
        case: dict[str, Any],
    ) -> None:
        work_dir, daemon, standin = nm_env
        extra_env: dict[str, str] = dict(case.get("env", {}))
        peer_mode = case.get("peer")
        if peer_mode == "unauthorized":
            extra_env["SILVASONIC_NETWORK_HELPER_ALLOWED_USERS"] = ""
            extra_env["SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS"] = str(os.getuid() + 99999)
        elif peer_mode == "uid_ok_gid_wrong":
            extra_env["SILVASONIC_NETWORK_HELPER_ALLOWED_USERS"] = pwd.getpwuid(os.getuid()).pw_name
            extra_env["SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS"] = str(os.getgid() + 99999)
        elif peer_mode == "comma_only_allowlist":
            extra_env["SILVASONIC_NETWORK_HELPER_ALLOWED_USERS"] = ""
            extra_env["SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS"] = " , "
        elif peer_mode == "comma_only_users_allowlist":
            extra_env["SILVASONIC_NETWORK_HELPER_ALLOWED_USERS"] = " , "
        elif peer_mode == "users_and_uids_union":
            extra_env["SILVASONIC_NETWORK_HELPER_ALLOWED_USERS"] = pwd.getpwuid(os.getuid()).pw_name
            extra_env["SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS"] = str(os.getuid() + 99999)

        given = dict(case.get("given", {}))
        if given.get("trial_running"):
            extra_env["SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S"] = "5"

        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env=extra_env,
        )
        _apply_given_state(standin, given, helper.state_dir)
        if given.get("nm_running") is False:
            await standin.stop()

        await helper.start()
        try:
            if given.get("trial_running"):
                standin.state.next_activation = ActivationPlan(hang=True)
                target_uuid = given["profiles"][0]["uuid"]
                started = await helper.call_op("connect", {"network_id": target_uuid})
                assert started["ok"] is True
                assert started["result"]["outcome"] == "running"

            before_profiles = (
                _snapshot_standin_profiles(standin)
                if case.get("expect_profiles_unchanged")
                else None
            )
            before_wireless_enabled = standin.state.wireless_enabled

            raw_request = build_case_request_bytes(case)
            if case.get("request_mode") == "half_line_timeout":
                raw_reply = await helper.send_without_eof(raw_request, timeout_s=15.0)
            else:
                raw_reply = await helper.send_raw(raw_request)

            if case["expect"] == "close_no_response":
                assert raw_reply == b"", f"Expected empty close, got {raw_reply!r}"
            else:
                assert raw_reply.endswith(b"\n"), f"Missing trailing LF: {raw_reply!r}"
                assert raw_reply.count(b"\n") == 1, f"Expected single JSON line: {raw_reply!r}"
                if "expect_max_response_bytes" in case:
                    assert len(raw_reply) <= int(case["expect_max_response_bytes"]), (
                        f"Response size {len(raw_reply)} exceeds "
                        f"{case['expect_max_response_bytes']}"
                    )
                reply = json.loads(raw_reply.decode("utf-8"))

                if "response_exact_golden" in case:
                    assert reply == load_golden(case["response_exact_golden"])

                if "response_shape" in case:
                    shape = case["response_shape"]
                    assert reply["v"] == shape["v"]
                    assert reply["id"] == shape["id"]
                    assert reply["ok"] is shape["ok"]
                    if "error" in shape:
                        assert reply["error"]["code"] == shape["error"]["code"]
                        if "errors" in shape["error"]:
                            assert reply["error"].get("errors") == shape["error"]["errors"]

                if "expect_error_entries_count" in case:
                    errs = reply["error"].get("errors")
                    assert isinstance(errs, list)
                    assert len(errs) == int(case["expect_error_entries_count"]), (
                        f"Expected {case['expect_error_entries_count']} error entries, "
                        f"got {len(errs)}"
                    )

                if before_profiles is not None:
                    assert _snapshot_standin_profiles(standin) == before_profiles
                    assert standin.state.wireless_enabled == before_wireless_enabled

                if "result_equals" in case:
                    assert reply["result"] == case["result_equals"]

                if "result_fields" in case:
                    for key, expected_val in case["result_fields"].items():
                        assert reply["result"][key] == expected_val

                for forbidden in case.get("forbidden_substrings", ()):
                    assert forbidden not in raw_reply.decode("utf-8", errors="replace")

                if case.get("expect_eof_after_first_line"):
                    # Verify second line's side effect (add_network) never happened
                    listed = await helper.call_op("list_networks")
                    assert listed["ok"] is True
                    assert listed["result"]["items"] == []

                if case.get("expect_checkpoint_rolled_back"):
                    assert standin.state.checkpoints == {}
                    assert len(standin.state.checkpoints_rolled_back) == 1

                if case.get("expect_followup_write_ok"):
                    standin.state.fail_add_connection = False
                    standin.state.fail_activate_call = False
                    followup = await helper.call_op("add_network", {"ssid": "followup-write"})
                    assert followup["ok"] is True

                if "expect_trial_final" in case:
                    final = await _poll_trial_finished(helper, timeout_s=8.0)
                    expected_final = case["expect_trial_final"]
                    assert final["outcome"] == expected_final["outcome"]
                    assert final["reason"] == expected_final["reason"]
                    assert final["finished_at"] is not None

                if "expect_profiles_after_trial" in case:
                    listed = await helper.call_op("list_networks")
                    assert listed["ok"] is True
                    actual = [
                        {
                            "ssid": item["ssid"],
                            "priority": item["priority"],
                            "hidden": item["hidden"],
                        }
                        for item in listed["result"]["items"]
                    ]
                    assert actual == case["expect_profiles_after_trial"]

                if "expect_profile_uuids_after_trial" in case:
                    actual_uuids = sorted(rec.uuid for rec in standin.state.profiles.values())
                    assert actual_uuids == sorted(case["expect_profile_uuids_after_trial"])

                if case.get("expect_no_get_secrets"):
                    assert not any(
                        method == "GetSecrets" for _, method in standin.state.method_log
                    ), f"Helper called GetSecrets: {standin.state.method_log}"

                if "expect_stored_profile_settings" in case:
                    expected_cfg = case["expect_stored_profile_settings"]
                    wifi_recs = [
                        rec
                        for rec in standin.state.profiles.values()
                        if rec.settings.get("connection", {}).get("type") is not None
                        and rec.settings["connection"]["type"].value == "802-11-wireless"
                    ]
                    assert len(wifi_recs) == 1, f"Expected 1 stored Wi-Fi profile, got {wifi_recs}"
                    rec = wifi_recs[0]
                    conn_sec = rec.settings["connection"]
                    wifi_sec = rec.settings["802-11-wireless"]
                    ipv4_sec = rec.settings.get("ipv4", {})
                    ipv6_sec = rec.settings.get("ipv6", {})
                    sec_sec = rec.settings.get("802-11-wireless-security", {})
                    if "autoconnect" in expected_cfg:
                        assert conn_sec["autoconnect"].value is expected_cfg["autoconnect"]
                    if "mode" in expected_cfg:
                        assert wifi_sec["mode"].value == expected_cfg["mode"]
                    if "ipv4_method" in expected_cfg:
                        assert ipv4_sec["method"].value == expected_cfg["ipv4_method"]
                    if "ipv6_method" in expected_cfg:
                        assert ipv6_sec["method"].value == expected_cfg["ipv6_method"]
                    if "key_mgmt" in expected_cfg:
                        assert sec_sec["key-mgmt"].value == expected_cfg["key_mgmt"]
                    if "psk_flags" in expected_cfg:
                        assert sec_sec["psk-flags"].value == expected_cfg["psk_flags"]
                    if "psk" in expected_cfg:
                        assert rec.psk == expected_cfg["psk"]
                    for absent_sec in expected_cfg.get("absent_sections", ()):
                        assert absent_sec not in rec.settings, (
                            f"Expected section {absent_sec!r} absent, got {rec.settings}"
                        )
                    for absent_key in expected_cfg.get("absent_keys", ()):
                        sec_name, key_name = absent_key.split(".", 1)
                        assert key_name not in rec.settings.get(sec_name, {}), (
                            f"Expected key {absent_key!r} absent"
                        )
                    if "exact_variants" in expected_cfg:
                        dbus_fast, _aio, _svc, _err = load_dbus_fast()
                        for dotted_key, var_spec in expected_cfg["exact_variants"].items():
                            sec_name, key_name = dotted_key.split(".", 1)
                            expected_var = _build_variant_from_spec(var_spec, dbus_fast.Variant)
                            actual_var = rec.settings.get(sec_name, {}).get(key_name)
                            assert actual_var == expected_var, (
                                f"Mismatch on {dotted_key}: {actual_var!r} != {expected_var!r}"
                            )

                if "expect_country_file_contents" in case:
                    country_file = helper.state_dir / "wifi-country"
                    assert (
                        country_file.read_text(encoding="utf-8")
                        == (case["expect_country_file_contents"])
                    )

                if "expect_checkpoint_timeout_s" in case:
                    assert len(standin.state.checkpoints_created) == 1
                    assert (
                        standin.state.checkpoints_created[0]["rollback_timeout_s"]
                        == case["expect_checkpoint_timeout_s"]
                    )
        finally:
            result = await helper.stop()
            assert result.returncode == 0
            for forbidden in case.get("forbidden_substrings", ()):
                assert forbidden not in result.stdout
                assert forbidden not in result.stderr

    @pytest.mark.usefixtures("helper_cmd")
    @pytest.mark.parametrize("case", _OPERATOR_CASES, ids=lambda c: c["name"])
    async def test_operator_case(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
        case: dict[str, Any],
    ) -> None:
        work_dir, daemon, standin = nm_env
        extra_env = dict(case.get("env", {}))
        non_primary_gid: int | None = None
        if case.get("use_non_primary_gid_as_socket_group"):
            non_primary_gid = _pick_non_primary_supplementary_gid(work_dir)
            extra_env["SILVASONIC_NETWORK_HELPER_SOCKET_GROUP"] = str(non_primary_gid)

        socket_path = work_dir / "helper.sock"
        if case.get("overlong_socket_path"):
            socket_path = work_dir / ("s" * 120 + ".sock")
        elif case.get("precreate_parent_symlink"):
            real_parent = work_dir / "real-parent"
            real_parent.mkdir()
            link_parent = work_dir / "link-parent"
            os.symlink(real_parent, link_parent)
            socket_path = link_parent / "helper.sock"

        state_dir = work_dir / "state"
        state_path = (
            state_dir / str(case["custom_state_path_name"])
            if "custom_state_path_name" in case
            else state_dir / "last_trial.json"
        )

        # Handle live-checkpoint restart recovery scenarios
        if "recovery_scenario" in case:
            scenario = case["recovery_scenario"]
            if scenario == "nm_absent_timeout":
                await standin.stop()
                state_dir.mkdir(parents=True, exist_ok=True)
                state_path.write_text(
                    json.dumps(
                        {
                            "network_id": "2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2",
                            "replaces_network_id": None,
                            "ssid": "example-guest",
                            "outcome": "running",
                            "reason": None,
                            "started_at": (datetime.now(UTC) - timedelta(hours=3)).isoformat(),
                            "finished_at": None,
                        }
                    ),
                    encoding="utf-8",
                )
                helper_nm = HelperProcess(
                    work_dir=work_dir,
                    dbus_address=daemon.address,
                    extra_env=extra_env,
                    state_dir=state_dir,
                    state_path=state_path,
                    socket_path=socket_path,
                )
                await helper_nm.start()
                try:
                    # Must stay running (refusing writes) even with old started_at
                    r0 = await helper_nm.call_op("add_network", {"ssid": "must-stay-locked-0"})
                    assert r0["ok"] is False
                    assert r0["error"]["code"] == "trial_running"

                    await asyncio.sleep(0.5)
                    r1 = await helper_nm.call_op("add_network", {"ssid": "must-stay-locked-1"})
                    assert r1["ok"] is False
                    assert r1["error"]["code"] == "trial_running"

                    # Wait for monotonic timeout (2 s) while NM stays absent
                    deadline = asyncio.get_running_loop().time() + 8.0
                    while asyncio.get_running_loop().time() < deadline:
                        disk = json.loads(state_path.read_text(encoding="utf-8"))
                        if disk["outcome"] != "running":
                            break
                        await asyncio.sleep(0.1)
                    else:
                        raise AssertionError("Monotonic NM-absent timeout never resolved trial")

                    await standin.start()
                    st = await helper_nm.call_op("status")
                    assert st["ok"] is True
                    final = st["result"]["last_trial"]
                    assert final["outcome"] == case["expected_last_trial_outcome"]
                    assert final["reason"] == case["expected_last_trial_reason"]
                    assert final["finished_at"] is not None
                finally:
                    res_nm = await helper_nm.stop()
                    assert res_nm.returncode == case.get("expected_exit_code", 0)
                return

            if scenario in (
                "transient_device_type_error",
                "transient_checkpoint_devices_error",
                "transient_active_conn_error",
                "transient_ip4_error",
                "transient_gateway_error",
                "transient_default_error",
            ):
                live_cp = scenario in (
                    "transient_device_type_error",
                    "transient_checkpoint_devices_error",
                )
                if scenario == "transient_gateway_error":
                    standin.state.ethernet_up = True
                    standin.state.wifi_gateway = "192.0.2.1"
                elif scenario == "transient_default_error":
                    standin.state.ethernet_up = False
                    standin.state.wifi_has_default_route = True
                    standin.state.wifi_gateway = ""
                old_id = standin.seed_wifi_profile(
                    ssid="household-wifi",
                    password="old-password-1",
                    active=live_cp,
                )
                old_rec = standin.find_profile_by_uuid(old_id)
                assert old_rec is not None
                old_path = old_rec.path

                if live_cp:
                    standin.seed_wifi_checkpoint(
                        rollback_timeout_s=30,
                        delete_new_connections=True,
                    )
                new_id = standin.seed_wifi_profile(
                    ssid="household-wifi",
                    password="new-password-2",
                    active=True,
                )

                if scenario == "transient_device_type_error":
                    standin.fail_next_property_read(
                        NM_DEVICE_IFACE,
                        "DeviceType",
                        error_name="org.freedesktop.DBus.Error.LimitsExceeded",
                    )
                elif scenario == "transient_checkpoint_devices_error":
                    standin.fail_next_property_read(
                        NM_CHECKPOINT_IFACE,
                        "Devices",
                        error_name="org.freedesktop.DBus.Error.LimitsExceeded",
                    )
                elif scenario == "transient_active_conn_error":
                    standin.fail_next_property_read(
                        NM_ACTIVE_CONN_IFACE,
                        "Type",
                        error_name="org.freedesktop.DBus.Error.LimitsExceeded",
                    )
                elif scenario == "transient_ip4_error":
                    standin.fail_next_property_read(
                        NM_IP4_CONFIG_IFACE,
                        "AddressData",
                        error_name="org.freedesktop.DBus.Error.LimitsExceeded",
                    )
                elif scenario == "transient_gateway_error":
                    standin.fail_next_property_read(
                        NM_IP4_CONFIG_IFACE,
                        "Gateway",
                        error_name="org.freedesktop.DBus.Error.LimitsExceeded",
                    )
                else:
                    standin.fail_next_property_read(
                        NM_ACTIVE_CONN_IFACE,
                        "Default",
                        error_name="org.freedesktop.DBus.Error.LimitsExceeded",
                    )

                state_dir.mkdir(parents=True, exist_ok=True)
                state_path.write_text(
                    json.dumps(
                        {
                            "network_id": new_id,
                            "replaces_network_id": old_id,
                            "ssid": "household-wifi",
                            "outcome": "running",
                            "reason": None,
                            "started_at": datetime.now(UTC).isoformat(),
                            "finished_at": None,
                        }
                    ),
                    encoding="utf-8",
                )
                helper_tr = HelperProcess(
                    work_dir=work_dir,
                    dbus_address=daemon.address,
                    extra_env=extra_env,
                    state_dir=state_dir,
                    state_path=state_path,
                    socket_path=socket_path,
                )
                await helper_tr.start()
                try:
                    # Wait until the background startup recovery consumes the injected
                    # one-shot D-Bus fault before polling status from the client side.
                    fault_deadline = asyncio.get_running_loop().time() + 15.0
                    while any(standin.state.fail_next_property_reads.values()):
                        if asyncio.get_running_loop().time() >= fault_deadline:
                            raise AssertionError("Recovery never triggered injected property fault")
                        await asyncio.sleep(0.02)
                    final = await _poll_trial_finished(helper_tr, timeout_s=15.0)
                    assert final["outcome"] == case["expected_last_trial_outcome"]
                    assert final["reason"] == case["expected_last_trial_reason"]
                    assert final["finished_at"] is not None
                    if live_cp:
                        assert standin.state.checkpoints == {}
                        assert len(standin.state.checkpoints_destroyed) == 1
                        assert standin.state.auto_rolled_back == []
                        destroy_idx = next(
                            i
                            for i, (_, m) in enumerate(standin.state.method_log)
                            if m == "CheckpointDestroy"
                        )
                        delete_idx = next(
                            i
                            for i, (p, m) in enumerate(standin.state.method_log)
                            if p == old_path and m == "Delete"
                        )
                        assert destroy_idx < delete_idx, (
                            f"Old profile deleted before CheckpointDestroy: "
                            f"{standin.state.method_log}"
                        )
                    assert standin.find_profile_by_uuid(old_id) is None
                    assert standin.find_profile_by_uuid(new_id) is not None
                finally:
                    res_tr = await helper_tr.stop()
                    assert res_tr.returncode == case.get("expected_exit_code", 0)
                return

            if scenario in (
                "activate_failure_rollback_and_restore",
                "activate_failure_clears_absent_trial",
            ):
                old_id = standin.seed_wifi_profile(
                    ssid="household-wifi",
                    password="old-password-1",
                    priority=10,
                    hidden=True,
                    active=(scenario == "activate_failure_rollback_and_restore"),
                )
                state_dir.mkdir(parents=True, exist_ok=True)
                if scenario == "activate_failure_rollback_and_restore":
                    prev_trial = {
                        "network_id": old_id,
                        "replaces_network_id": None,
                        "ssid": "household-wifi",
                        "outcome": "connected",
                        "reason": None,
                        "started_at": "2026-12-06T10:15:00Z",
                        "finished_at": "2026-12-06T10:15:09Z",
                    }
                    state_path.write_text(json.dumps(prev_trial), encoding="utf-8")

                helper_af = HelperProcess(
                    work_dir=work_dir,
                    dbus_address=daemon.address,
                    extra_env=extra_env,
                    state_dir=state_dir,
                    state_path=state_path,
                    socket_path=socket_path,
                )
                await helper_af.start()
                try:
                    standin.state.fail_activate_call = True
                    if scenario == "activate_failure_rollback_and_restore":
                        resp = await helper_af.call_op(
                            "update_network",
                            {"network_id": old_id, "password": "new-password-2"},
                        )
                    else:
                        resp = await helper_af.call_op("connect", {"network_id": old_id})
                    assert resp["ok"] is False
                    assert resp["error"]["code"] == "internal"
                    assert standin.state.checkpoints == {}
                    assert len(standin.state.checkpoints_rolled_back) == 1
                    assert [p.uuid for p in standin.state.profiles.values()] == [old_id]

                    st_after = await helper_af.call_op("status")
                    assert st_after["ok"] is True
                    if scenario == "activate_failure_rollback_and_restore":
                        assert st_after["result"]["last_trial"]["outcome"] == "connected"
                        assert (
                            st_after["result"]["last_trial"]["finished_at"]
                            == "2026-12-06T10:15:09Z"
                        )
                        disk = json.loads(state_path.read_text(encoding="utf-8"))
                        assert disk["outcome"] == "connected"
                        assert disk["finished_at"] == "2026-12-06T10:15:09Z"
                    else:
                        assert st_after["result"]["last_trial"] is None
                        assert not state_path.exists()

                    # Helper must not stay wedged in trial_running
                    standin.state.fail_activate_call = False
                    followup = await helper_af.call_op("add_network", {"ssid": "after-act-fail"})
                    assert followup["ok"] is True
                finally:
                    res_af = await helper_af.stop()
                    assert res_af.returncode == case.get("expected_exit_code", 0)
                return

            if scenario == "silent_nm_running_trial":
                pid = standin.seed_wifi_profile(ssid="silent-trial", password="example-password")
                standin.state.next_activation = ActivationPlan(hang=True)
                helper_snm = HelperProcess(
                    work_dir=work_dir,
                    dbus_address=daemon.address,
                    extra_env=extra_env,
                    state_dir=state_dir,
                    state_path=state_path,
                    socket_path=socket_path,
                )
                await helper_snm.start()
                try:
                    conn = await helper_snm.call_op("connect", {"network_id": pid})
                    assert conn["ok"] is True
                    assert conn["result"]["outcome"] == "running"
                    standin.make_silent()
                    deadline = asyncio.get_running_loop().time() + 15.0
                    while asyncio.get_running_loop().time() < deadline:
                        disk = json.loads(state_path.read_text(encoding="utf-8"))
                        if disk["outcome"] != "running":
                            break
                        await asyncio.sleep(0.1)
                    else:
                        raise AssertionError("Running trial never rolled back while NM was silent")
                    assert disk["outcome"] == case["expected_last_trial_outcome"]
                    assert disk["reason"] == case["expected_last_trial_reason"]
                    assert disk["finished_at"] is not None
                finally:
                    res_snm = await helper_snm.stop()
                    assert res_snm.returncode == case.get("expected_exit_code", 0)
                return

            if scenario == "silent_nm_startup":
                standin.make_silent()
                state_dir.mkdir(parents=True, exist_ok=True)
                state_path.write_text(
                    json.dumps(
                        {
                            "network_id": "2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2",
                            "replaces_network_id": None,
                            "ssid": "silent-start-net",
                            "outcome": "running",
                            "reason": None,
                            "started_at": datetime.now(UTC).isoformat(),
                            "finished_at": None,
                        }
                    ),
                    encoding="utf-8",
                )
                helper_ss = HelperProcess(
                    work_dir=work_dir,
                    dbus_address=daemon.address,
                    extra_env=extra_env,
                    state_dir=state_dir,
                    state_path=state_path,
                    socket_path=socket_path,
                )
                # Startup must bind socket and emit READY=1 without waiting on the 10 s D-Bus
                # timeout (harness uses standard 10 s ready limit; TRIAL_TIMEOUT_S=15).
                await helper_ss.start(expect_ready=True)
                try:
                    # While trial state is unresolved, writes are refused with trial_running
                    refused = await helper_ss.call_op(
                        "add_network", {"ssid": "blocked-silent-start"}, timeout_s=5.0
                    )
                    assert refused["ok"] is False
                    assert refused["error"]["code"] == "trial_running"
                finally:
                    res_ss = await helper_ss.stop()
                    assert res_ss.returncode == case.get("expected_exit_code", 0)
                return

            if scenario == "silent_nm_startup_timeout":
                standin.make_silent()
                state_dir.mkdir(parents=True, exist_ok=True)
                state_path.write_text(
                    json.dumps(
                        {
                            "network_id": "2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2",
                            "replaces_network_id": None,
                            "ssid": "silent-start-timeout-net",
                            "outcome": "running",
                            "reason": None,
                            "started_at": datetime.now(UTC).isoformat(),
                            "finished_at": None,
                        }
                    ),
                    encoding="utf-8",
                )
                helper_sst = HelperProcess(
                    work_dir=work_dir,
                    dbus_address=daemon.address,
                    extra_env=extra_env,
                    state_dir=state_dir,
                    state_path=state_path,
                    socket_path=socket_path,
                )
                await helper_sst.start(expect_ready=True)
                try:
                    deadline = asyncio.get_running_loop().time() + 15.0
                    while asyncio.get_running_loop().time() < deadline:
                        disk = json.loads(state_path.read_text(encoding="utf-8"))
                        if disk["outcome"] != "running":
                            break
                        await asyncio.sleep(0.1)
                    else:
                        raise AssertionError(
                            "Startup recovery never rolled back while NM was silent"
                        )
                    assert disk["outcome"] == case["expected_last_trial_outcome"]
                    assert disk["reason"] == case["expected_last_trial_reason"]
                    assert disk["finished_at"] is not None
                finally:
                    res_sst = await helper_sst.stop()
                    assert res_sst.returncode == case.get("expected_exit_code", 0)
                return

            if scenario == "silent_nm_request":
                helper_sr = HelperProcess(
                    work_dir=work_dir,
                    dbus_address=daemon.address,
                    extra_env=extra_env,
                    state_dir=state_dir,
                    state_path=state_path,
                    socket_path=socket_path,
                )
                await helper_sr.start()
                try:
                    standin.make_silent()
                    st = await helper_sr.call_op("status", timeout_s=10.0)
                    assert st["ok"] is False
                    assert st["error"]["code"] == "networkmanager_unavailable"
                finally:
                    res_sr = await helper_sr.stop()
                    assert res_sr.returncode == case.get("expected_exit_code", 0)
                return

            if scenario == "nm_restart_during_password_trial":
                old_id = standin.seed_wifi_profile(
                    ssid="household-wifi",
                    password="old-password-1",
                    priority=10,
                    active=True,
                )
                standin.state.next_activation = ActivationPlan(hang=True)
                helper_nmr = HelperProcess(
                    work_dir=work_dir,
                    dbus_address=daemon.address,
                    extra_env=extra_env,
                    state_dir=state_dir,
                    state_path=state_path,
                    socket_path=socket_path,
                )
                await helper_nmr.start()
                try:
                    upd = await helper_nmr.call_op(
                        "update_network",
                        {"network_id": old_id, "password": "mistyped-password-2"},
                    )
                    assert upd["ok"] is True
                    new_id = upd["result"]["trial"]["network_id"]
                    assert new_id != old_id
                    # Simulate NM restarting mid-trial: in-memory checkpoint lost, old profile back
                    standin.simulate_nm_restart_losing_checkpoints(reconnect_uuid=old_id)

                    final = await _poll_trial_finished(helper_nmr, timeout_s=10.0)
                    assert final["outcome"] == case["expected_last_trial_outcome"]
                    assert final["reason"] == case["expected_last_trial_reason"]
                    assert standin.find_profile_by_uuid(old_id) is not None
                    assert standin.find_profile_by_uuid(new_id) is None
                finally:
                    res_nmr = await helper_nmr.stop()
                    assert res_nmr.returncode == case.get("expected_exit_code", 0)
                return

            if scenario in (
                "reboot_orphan_removed",
                "reboot_orphan_kept_old_gone",
                "reboot_orphan_kept_active",
                "reboot_orphan_kept_activating",
            ):
                old_id = "7d3c9a0e-5b1f-4c2a-9e8d-1f2a3b4c5d6e"
                if scenario != "reboot_orphan_kept_old_gone":
                    standin.seed_wifi_profile(
                        profile_uuid=old_id,
                        ssid="household-wifi",
                        password="old-password-1",
                        active=False,
                    )
                new_id = standin.seed_wifi_profile(
                    ssid="household-wifi",
                    password="typo-password-2",
                    active=(scenario == "reboot_orphan_kept_active"),
                    activating=(scenario == "reboot_orphan_kept_activating"),
                    ipv4=None,
                )
                state_dir.mkdir(parents=True, exist_ok=True)
                state_path.write_text(
                    json.dumps(
                        {
                            "network_id": new_id,
                            "replaces_network_id": old_id,
                            "ssid": "household-wifi",
                            "outcome": "running",
                            "reason": None,
                            "started_at": datetime.now(UTC).isoformat(),
                            "finished_at": None,
                        }
                    ),
                    encoding="utf-8",
                )
                helper_rb = HelperProcess(
                    work_dir=work_dir,
                    dbus_address=daemon.address,
                    extra_env=extra_env,
                    state_dir=state_dir,
                    state_path=state_path,
                    socket_path=socket_path,
                )
                await helper_rb.start()
                try:
                    final = await _poll_trial_finished(helper_rb, timeout_s=6.0)
                    assert final["outcome"] == case["expected_last_trial_outcome"]
                    assert final["reason"] == case["expected_last_trial_reason"]
                    if scenario == "reboot_orphan_removed":
                        assert standin.find_profile_by_uuid(old_id) is not None
                        assert standin.find_profile_by_uuid(new_id) is None
                    elif scenario == "reboot_orphan_kept_old_gone":
                        assert standin.find_profile_by_uuid(old_id) is None
                        assert standin.find_profile_by_uuid(new_id) is not None
                    else:
                        assert standin.find_profile_by_uuid(old_id) is not None
                        assert standin.find_profile_by_uuid(new_id) is not None
                finally:
                    res_rb = await helper_rb.stop()
                    assert res_rb.returncode == case.get("expected_exit_code", 0)
                return

            stable_id = standin.seed_wifi_profile(
                ssid="stable-net",
                password="stable-password-1",
                active=True,
                timestamp=1_700_000_000,
            )
            target_id = standin.seed_wifi_profile(
                ssid="candidate-net",
                password="candidate-password-1",
                timestamp=1_750_000_000 if scenario == "rollback_edited_active" else 0,
            )
            if scenario == "rollback_edited_active":
                standin.seed_wifi_profile(
                    ssid="older-net", password="older-password-1", timestamp=1_600_000_000
                )
            standin.state.next_activation = ActivationPlan(hang=True)

            helper1 = HelperProcess(
                work_dir=work_dir,
                dbus_address=daemon.address,
                extra_env=extra_env,
                state_dir=state_dir,
                state_path=state_path,
                socket_path=socket_path,
            )
            await helper1.start()
            if scenario == "rollback_edited_active":
                edited = await helper1.call_op(
                    "update_network", {"network_id": stable_id, "priority": 7}
                )
                assert edited["ok"] is True
            started = await helper1.call_op("connect", {"network_id": target_id})
            assert started["ok"] is True
            assert started["result"]["outcome"] == "running"
            standin.state.next_activation = ActivationPlan()
            killed = await helper1.stop(sig=signal.SIGKILL)
            assert killed.returncode == -signal.SIGKILL

            if scenario == "rollback_past_started_at":
                disk = json.loads(state_path.read_text(encoding="utf-8"))
                disk["started_at"] = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
                state_path.write_text(json.dumps(disk), encoding="utf-8")
            elif scenario == "rollback_future_started_at":
                disk = json.loads(state_path.read_text(encoding="utf-8"))
                disk["started_at"] = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
                state_path.write_text(json.dumps(disk), encoding="utf-8")

            helper2 = HelperProcess(
                work_dir=work_dir,
                dbus_address=daemon.address,
                extra_env=extra_env,
                state_dir=state_dir,
                state_path=state_path,
                socket_path=socket_path,
            )
            await helper2.start()
            try:
                if scenario == "rollback_past_started_at":
                    # Wait past the old buggy 1.5s fallback while the 30s checkpoint lives
                    await asyncio.sleep(1.7)
                    assert standin.state.checkpoints, "precondition: checkpoint still live"
                elif scenario == "no_default_route_rollback":
                    standin.complete_activation(
                        target_id,
                        ipv4_address="192.0.2.55",
                        has_default_route=False,
                        gateway="",
                    )
                    await asyncio.sleep(0.6)
                    assert standin.state.checkpoints, "unrouted trial must not destroy checkpoint"

                st_live = await helper2.call_op("status")
                assert st_live["ok"] is True
                assert st_live["result"]["last_trial"]["outcome"] == "running"

                blocked = await helper2.call_op("add_network", {"ssid": "blocked-during-recovery"})
                assert blocked["ok"] is False
                assert blocked["error"]["code"] == "trial_running"

                # Fire the outcome deterministically instead of racing a short wall-clock timer
                if scenario == "connected":
                    standin.complete_activation(target_id)
                else:
                    standin.trigger_checkpoint_rollback()

                final = await _poll_trial_finished(helper2, timeout_s=10.0)
                assert final["outcome"] == case["expected_last_trial_outcome"]
                assert final["reason"] == case["expected_last_trial_reason"]
                assert final["finished_at"] is not None
                if scenario != "connected":
                    assert standin.state.active_wifi_uuid == stable_id
            finally:
                res2 = await helper2.stop()
                assert res2.returncode == case.get("expected_exit_code", 0)
            return

        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env=extra_env,
            state_dir=state_dir,
            state_path=state_path,
            socket_path=socket_path,
        )

        if "precreate_regular_file_at_socket" in case:
            helper.socket_path.write_text(
                case["precreate_regular_file_at_socket"], encoding="utf-8"
            )

        symlink_target: Path | None = None
        if "precreate_symlink_at_socket" in case:
            symlink_target = work_dir / "symlink-target.txt"
            symlink_target.write_text(case["precreate_symlink_at_socket"], encoding="utf-8")
            os.symlink(symlink_target, helper.socket_path)

        if "seed_last_trial" in case:
            helper.state_dir.mkdir(parents=True, exist_ok=True)
            helper.state_path.write_text(json.dumps(case["seed_last_trial"]), encoding="utf-8")

        if "seed_corrupt_last_trial" in case:
            helper.state_dir.mkdir(parents=True, exist_ok=True)
            helper.state_path.write_text(case["seed_corrupt_last_trial"], encoding="utf-8")

        if "seed_last_trial_hex" in case:
            helper.state_dir.mkdir(parents=True, exist_ok=True)
            helper.state_path.write_bytes(bytes.fromhex(case["seed_last_trial_hex"]))

        if "seed_wifi_country" in case:
            helper.state_dir.mkdir(parents=True, exist_ok=True)
            (helper.state_dir / "wifi-country").write_text(
                case["seed_wifi_country"], encoding="utf-8"
            )

        if "seed_wifi_country_hex" in case:
            helper.state_dir.mkdir(parents=True, exist_ok=True)
            (helper.state_dir / "wifi-country").write_bytes(
                bytes.fromhex(case["seed_wifi_country_hex"])
            )

        precreate_dir_state = bool(case.get("precreate_dir_at_state_path"))
        if precreate_dir_state:
            helper.state_path.mkdir(parents=True, exist_ok=True)

        precreate_dir_country = bool(case.get("precreate_dir_at_country_path"))
        if precreate_dir_country:
            (helper.state_dir / "wifi-country").mkdir(parents=True, exist_ok=True)

        readonly_state = bool(case.get("readonly_state_dir"))
        if readonly_state:
            helper.state_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(helper.state_dir, 0o555)

        try:
            expected_rc = case.get("expected_exit_code", 0)
            if expected_rc != 0:
                await helper.start(expect_ready=False)
                result = await helper.wait_exit()
                assert result.returncode == expected_rc
                assert result.datagrams == [
                    item.encode("utf-8") for item in case.get("expect_notify_datagrams", [])
                ]
                if case.get("expect_socket_created") is False:
                    assert not helper.socket_path.exists()
                if case.get("expect_regular_file_intact"):
                    assert (
                        helper.socket_path.read_text(encoding="utf-8")
                        == case["precreate_regular_file_at_socket"]
                    )
                if case.get("expect_symlink_target_intact"):
                    assert helper.socket_path.is_symlink()
                    assert symlink_target is not None
                    assert (
                        symlink_target.read_text(encoding="utf-8")
                        == case["precreate_symlink_at_socket"]
                    )
                if "expect_json_error_event" in case:
                    events = [
                        json.loads(line) for line in result.stdout.splitlines() if line.strip()
                    ]
                    assert any(
                        ev.get("event") == case["expect_json_error_event"]
                        and ev.get("level") == "error"
                        for ev in events
                    ), (
                        f"Missing structured error event in stdout={result.stdout!r}, "
                        f"stderr={result.stderr!r}"
                    )
                if case.get("expect_stderr_empty"):
                    assert result.stderr == "", f"Unexpected stderr traceback: {result.stderr!r}"
                return

            await helper.start(expect_ready=True)
            stop_sig = signal.SIGINT if case.get("stop_signal") == "SIGINT" else signal.SIGTERM
            try:
                if "expected_ready_datagram" in case:
                    assert helper.datagrams[0] == case["expected_ready_datagram"].encode("utf-8")
                if "expected_socket_mode_octal" in case:
                    mode = stat.S_IMODE(os.stat(helper.socket_path).st_mode)
                    assert mode == int(case["expected_socket_mode_octal"], 8)
                if case.get("expect_socket_gid_matches_non_primary"):
                    assert non_primary_gid is not None
                    assert non_primary_gid != os.getgid()
                    assert os.lstat(helper.socket_path).st_gid == non_primary_gid
                if "custom_state_path_name" in case:
                    pid = standin.seed_wifi_profile(ssid="custom-state-net")
                    standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.05)
                    conn = await helper.call_op("connect", {"network_id": pid})
                    assert conn["ok"] is True
                    await _poll_trial_finished(helper, timeout_s=6.0)
                    assert helper.state_path.is_file()
                    fmode = stat.S_IMODE(os.stat(helper.state_path).st_mode)
                    assert fmode == int(case["expected_file_mode_octal"], 8)
                elif readonly_state or precreate_dir_state:
                    pid = standin.seed_wifi_profile(ssid="ro-state-net")
                    standin.state.next_activation = ActivationPlan(hang=True)
                    conn = await helper.call_op("connect", {"network_id": pid})
                    assert conn["ok"] is True
                    trial = await _poll_trial_finished(helper, timeout_s=6.0)
                    assert trial["outcome"] == case["expected_last_trial_outcome"]
                    assert trial["reason"] == case["expected_last_trial_reason"]
                    if case.get("expect_no_temp_files_in_state_dir"):
                        leftovers = [
                            p.name for p in helper.state_dir.iterdir() if p != helper.state_path
                        ]
                        assert leftovers == [], f"Leftover temp files in state dir: {leftovers}"
                if case.get("expected_last_trial_null"):
                    status = await helper.call_op("status")
                    assert status["ok"] is True
                    assert status["result"]["last_trial"] is None
                if (
                    "expected_last_trial_outcome" in case
                    and not readonly_state
                    and not precreate_dir_state
                ):
                    if case["expected_last_trial_outcome"] != "running":
                        trial = await _poll_trial_finished(helper, timeout_s=6.0)
                    else:
                        status = await helper.call_op("status")
                        assert status["ok"] is True
                        trial = status["result"]["last_trial"]
                    assert trial is not None
                    assert trial["outcome"] == case["expected_last_trial_outcome"]
                    assert trial["reason"] == case["expected_last_trial_reason"]
                    if case.get("expected_last_trial_finished_non_null"):
                        assert trial["finished_at"] is not None
                    if "expected_file_mode_octal" in case:
                        fmode = stat.S_IMODE(os.stat(helper.state_path).st_mode)
                        assert fmode == int(case["expected_file_mode_octal"], 8)
                if "expected_initial_country" in case:
                    st0 = await helper.call_op("status")
                    assert st0["ok"] is True
                    assert st0["result"]["wifi"]["country"] == case["expected_initial_country"]
                if "set_country" in case:
                    upd = await helper.call_op("update_wifi", {"country": case["set_country"]})
                    if "expect_country_update_error" in case:
                        assert upd["ok"] is False
                        assert upd["error"]["code"] == case["expect_country_update_error"]
                        if case.get("expect_no_temp_files_in_state_dir"):
                            leftovers = [
                                p.name
                                for p in helper.state_dir.iterdir()
                                if p.name != "wifi-country"
                            ]
                            assert leftovers == [], f"Leftover temp files in state dir: {leftovers}"
                    else:
                        assert upd["ok"] is True
                        assert upd["result"]["country"] == case["expected_updated_country"]
                        assert (helper.state_dir / "wifi-country").read_text(encoding="utf-8") == (
                            case["expected_persisted_country_file"]
                        )
                        st1 = await helper.call_op("status")
                        assert st1["ok"] is True
                        assert st1["result"]["wifi"]["country"] == case["expected_updated_country"]
            finally:
                result = await helper.stop(sig=stop_sig)
                assert result.returncode == expected_rc
                if "expected_stopping_datagram" in case:
                    assert case["expected_stopping_datagram"].encode("utf-8") in result.datagrams
                if case.get("expect_socket_unlinked_on_exit"):
                    assert not helper.socket_path.exists()
                if "expect_json_log_event" in case:
                    events = [
                        json.loads(line) for line in result.stdout.splitlines() if line.strip()
                    ]
                    assert any(ev.get("event") == case["expect_json_log_event"] for ev in events), (
                        f"Missing log event {case['expect_json_log_event']!r} in {result.stdout!r}"
                    )
        finally:
            if readonly_state:
                os.chmod(helper.state_dir, 0o755)


# --- R1/R8: Full-object equality against all 21 golden answers through the process ---


def _send_golden_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"


@pytest.mark.integration
@pytest.mark.usefixtures("helper_cmd")
class TestGoldenAnswersThroughProcess:
    """Holds the live helper binary to every golden response & error file (exact key sets)."""

    async def test_status_golden_fresh_active_and_error(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        work_dir, daemon, standin = nm_env
        req_bytes = _send_golden_bytes(load_golden("status.request"))

        # 1. status.response-fresh (exact equality)
        standin.seed_non_wifi_profile(
            profile_uuid="setup-ap-fresh",
            connection_type="802-11-wireless",
            mode="ap",
            ssid="Silvasonic-0001",
        )
        standin.state.active_ap_uuid = "setup-ap-fresh"
        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            fresh = json.loads((await helper.send_raw(req_bytes)).decode("utf-8"))
            assert fresh == load_golden("status.response-fresh")
        finally:
            await helper.stop()

        # 2. status.response (full structure & values; normalize NM-unprovided connected_at)
        standin.state.active_ap_uuid = None
        standin.state.ethernet_up = True
        standin.state.ethernet_ipv4 = "192.0.2.40"
        standin.state.wifi_bitrate_kbps = 433_000
        standin.seed_access_point(
            ssid=b"example-network",
            strength=72,
            frequency=5180,
            flags=NM_802_11_AP_FLAGS_PRIVACY,
            wpa_flags=NM_802_11_AP_SEC_KEY_MGMT_PSK,
            active=True,
        )
        standin.seed_wifi_profile(
            profile_uuid="7d3c9a0e-5b1f-4c2a-9e8d-1f2a3b4c5d6e",
            ssid="example-network",
            password="example-password",
            priority=10,
            active=True,
            ipv4="192.0.2.55",
        )
        golden_status = load_golden("status.response")
        helper2 = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        helper2.state_dir.mkdir(parents=True, exist_ok=True)
        (helper2.state_dir / "wifi-country").write_text("DE\n", encoding="utf-8")
        helper2.state_path.write_text(
            json.dumps(golden_status["result"]["last_trial"]), encoding="utf-8"
        )
        await helper2.start()
        try:
            active_resp = json.loads((await helper2.send_raw(req_bytes)).decode("utf-8"))
            # Connected timestamps are None over D-Bus; normalize only those two fields.
            assert "connected_at" in active_resp["result"]["uplink"]
            assert "connected_at" in active_resp["result"]["wifi"]["link"]
            active_resp["result"]["uplink"]["connected_at"] = golden_status["result"]["uplink"][
                "connected_at"
            ]
            active_resp["result"]["wifi"]["link"]["connected_at"] = golden_status["result"]["wifi"][
                "link"
            ]["connected_at"]
            assert active_resp == golden_status

            # 3. status.error (exact equality when NM is absent)
            await standin.stop()
            err_resp = json.loads((await helper2.send_raw(req_bytes)).decode("utf-8"))
            assert err_resp == load_golden("status.error")
        finally:
            await helper2.stop()

    async def test_update_wifi_scan_and_list_networks_golden_answers(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = True
        standin.seed_wifi_profile(
            profile_uuid="7d3c9a0e-5b1f-4c2a-9e8d-1f2a3b4c5d6e",
            ssid="example-network",
            password="example-password",
            priority=10,
            active=True,
        )
        standin.seed_access_point(
            ssid=b"example-network",
            strength=72,
            frequency=5180,
            flags=NM_802_11_AP_FLAGS_PRIVACY,
            wpa_flags=NM_802_11_AP_SEC_KEY_MGMT_PSK,
            active=True,
        )
        standin.seed_access_point(
            ssid=b"example-guest",
            strength=40,
            frequency=2437,
            flags=0,
            wpa_flags=0,
            rsn_flags=0,
        )

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        helper.state_dir.mkdir(parents=True, exist_ok=True)
        (helper.state_dir / "wifi-country").write_text("DE\n", encoding="utf-8")
        await helper.start()
        try:
            # scan.response (exact equality: example-network known, example-guest unknown)
            scan_req = _send_golden_bytes(load_golden("scan.request"))
            assert json.loads((await helper.send_raw(scan_req)).decode("utf-8")) == load_golden(
                "scan.response"
            )

            # scan.error (exact equality)
            standin.state.fail_scan = True
            assert json.loads((await helper.send_raw(scan_req)).decode("utf-8")) == load_golden(
                "scan.error"
            )
            standin.state.fail_scan = False

            # list_networks.response (exact equality once example-guest profile is also seeded)
            standin.seed_wifi_profile(
                profile_uuid="2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2",
                ssid="example-guest",
                password=None,
                priority=0,
                active=False,
            )
            list_req = _send_golden_bytes(load_golden("list_networks.request"))
            assert json.loads((await helper.send_raw(list_req)).decode("utf-8")) == load_golden(
                "list_networks.response"
            )

            # update_wifi.error (exact equality when Wi-Fi is sole uplink)
            standin.state.ethernet_up = False
            upd_wifi_req = _send_golden_bytes(load_golden("update_wifi.request"))
            assert json.loads((await helper.send_raw(upd_wifi_req)).decode("utf-8")) == load_golden(
                "update_wifi.error"
            )

            # update_wifi.response (exact equality when Ethernet is up)
            standin.state.ethernet_up = True
            assert json.loads((await helper.send_raw(upd_wifi_req)).decode("utf-8")) == load_golden(
                "update_wifi.response"
            )

            # list_networks.error (exact equality when NM is absent)
            await standin.stop()
            assert json.loads((await helper.send_raw(list_req)).decode("utf-8")) == load_golden(
                "list_networks.error"
            )
        finally:
            await helper.stop()

    async def test_add_update_remove_and_connect_golden_answers(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        work_dir, daemon, standin = nm_env
        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "5"},
        )
        await helper.start()
        try:
            # 1. add_network.response (exact equality with generated UUID normalized)
            add_resp = json.loads(
                (
                    await helper.send_raw(_send_golden_bytes(load_golden("add_network.request")))
                ).decode("utf-8")
            )
            expected_add = load_golden("add_network.response")
            uuid.UUID(add_resp["result"]["id"])
            add_resp["result"]["id"] = expected_add["result"]["id"]
            assert add_resp == expected_add

            # 2. add_network.response-open (exact equality with generated UUID normalized)
            add_open_resp = json.loads(
                (
                    await helper.send_raw(
                        _send_golden_bytes(load_golden("add_network.request-open"))
                    )
                ).decode("utf-8")
            )
            expected_add_open = load_golden("add_network.response-open")
            uuid.UUID(add_open_resp["result"]["id"])
            add_open_resp["result"]["id"] = expected_add_open["result"]["id"]
            assert add_open_resp == expected_add_open

            # 3. add_network.error (exact envelope/error keys & code/errors; detail non-normative)
            bad_add = load_golden("add_network.request")
            bad_add["args"]["password"] = "short"
            add_err = json.loads(
                (await helper.send_raw(_send_golden_bytes(bad_add))).decode("utf-8")
            )
            expected_add_err = load_golden("add_network.error")
            assert isinstance(add_err["error"]["detail"], str) and add_err["error"]["detail"]
            assert "short" not in add_err["error"]["detail"]
            add_err["error"]["detail"] = expected_add_err["error"]["detail"]
            assert add_err == expected_add_err

            # 4. connect.error (exact equality before guest profile exists with golden UUID)
            conn_req = _send_golden_bytes(load_golden("connect.request"))
            assert json.loads((await helper.send_raw(conn_req)).decode("utf-8")) == load_golden(
                "connect.error"
            )

            # Seed exact golden UUIDs for update_network, remove_network, and connect
            standin.seed_wifi_profile(
                profile_uuid="7d3c9a0e-5b1f-4c2a-9e8d-1f2a3b4c5d6e",
                ssid="example-network",
                password="example-password",
                priority=10,
                active=True,
            )
            standin.seed_wifi_profile(
                profile_uuid="5a6b7c8d-9e0f-4a1b-8c2d-3e4f5a6b7c8d",
                ssid="example-garden",
                password="garden-password",
                priority=5,
                active=False,
            )
            standin.seed_wifi_profile(
                profile_uuid="2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2",
                ssid="example-guest",
                password=None,
                priority=0,
                active=False,
            )

            # 5. update_network.response-open (exact equality)
            assert json.loads(
                (
                    await helper.send_raw(
                        _send_golden_bytes(load_golden("update_network.request-open"))
                    )
                ).decode("utf-8")
            ) == load_golden("update_network.response-open")

            # 6. update_network.response-priority (exact equality)
            upd_prio_req = _send_golden_bytes(load_golden("update_network.request-priority"))
            assert json.loads((await helper.send_raw(upd_prio_req)).decode("utf-8")) == load_golden(
                "update_network.response-priority"
            )

            # 7. remove_network.error (exact equality when Wi-Fi is sole uplink)
            standin.state.ethernet_up = False
            rm_req = _send_golden_bytes(load_golden("remove_network.request"))
            assert json.loads((await helper.send_raw(rm_req)).decode("utf-8")) == load_golden(
                "remove_network.error"
            )

            # 8. update_network.response (active password -> trial; normalize UUID & started_at)
            standin.state.next_activation = ActivationPlan(hang=True)
            upd_pw_resp = json.loads(
                (
                    await helper.send_raw(_send_golden_bytes(load_golden("update_network.request")))
                ).decode("utf-8")
            )
            expected_upd_pw = load_golden("update_network.response")
            uuid.UUID(upd_pw_resp["result"]["trial"]["network_id"])
            assert upd_pw_resp["result"]["trial"]["started_at"] is not None
            upd_pw_resp["result"]["trial"]["network_id"] = expected_upd_pw["result"]["trial"][
                "network_id"
            ]
            upd_pw_resp["result"]["trial"]["started_at"] = expected_upd_pw["result"]["trial"][
                "started_at"
            ]
            assert upd_pw_resp == expected_upd_pw

            # 9. update_network.error (exact equality: trial_running while trial active)
            assert json.loads((await helper.send_raw(upd_prio_req)).decode("utf-8")) == load_golden(
                "update_network.error"
            )
        finally:
            await helper.stop()

        # 10. connect.response + remove_network.response (exact equality on clean helper)
        standin.state.checkpoints.clear()
        standin.state.ethernet_up = True
        standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.05)
        helper2 = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper2.start()
        try:
            await _poll_trial_finished(helper2, timeout_s=6.0)
            rm_req = _send_golden_bytes(load_golden("remove_network.request"))
            assert json.loads((await helper2.send_raw(rm_req)).decode("utf-8")) == load_golden(
                "remove_network.response"
            )

            conn_resp = json.loads(
                (await helper2.send_raw(_send_golden_bytes(load_golden("connect.request")))).decode(
                    "utf-8"
                )
            )
            expected_conn = load_golden("connect.response")
            assert conn_resp["result"]["started_at"] is not None
            conn_resp["result"]["started_at"] = expected_conn["result"]["started_at"]
            assert conn_resp == expected_conn
            await _poll_trial_finished(helper2)
        finally:
            await helper2.stop()


# --- R6: Every operation, every safety guarantee, concurrency, D-Bus & secrets ---


@pytest.mark.integration
@pytest.mark.usefixtures("helper_cmd")
class TestOperationsAndSafetyThroughProcess:
    """Full end-to-end behavioural coverage through the external helper process and D-Bus."""

    async def test_all_operations_and_api_client_roundtrip(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = True
        standin.seed_non_wifi_profile(profile_uuid="eth-01", connection_type="802-3-ethernet")
        standin.seed_non_wifi_profile(profile_uuid="vpn-01", connection_type="vpn")
        standin.seed_non_wifi_profile(profile_uuid="br-01", connection_type="bridge")
        standin.seed_non_wifi_profile(
            profile_uuid="ap-01",
            connection_type="802-11-wireless",
            mode="ap",
            ssid="Silvasonic-0001",
        )
        standin.seed_access_point(
            ssid=b"forest-home",
            strength=82,
            frequency=5180,
            flags=NM_802_11_AP_FLAGS_PRIVACY,
            wpa_flags=NM_802_11_AP_SEC_KEY_MGMT_PSK,
            active=True,
        )
        # Weaker duplicate SSID should be deduplicated
        standin.seed_access_point(
            ssid=b"forest-home",
            strength=41,
            frequency=2437,
            flags=NM_802_11_AP_FLAGS_PRIVACY,
            wpa_flags=NM_802_11_AP_SEC_KEY_MGMT_PSK,
        )
        # Open AP, Enterprise AP, hidden AP (must be omitted), invalid UTF-8 SSID
        standin.seed_access_point(
            ssid=b"open-meadow",
            strength=55,
            frequency=2412,
            flags=0,
            wpa_flags=0,
            rsn_flags=0,
        )
        standin.seed_access_point(
            ssid=b"campus-8021x",
            strength=30,
            frequency=6115,
            flags=NM_802_11_AP_FLAGS_PRIVACY,
            wpa_flags=0,
            rsn_flags=NM_802_11_AP_SEC_KEY_MGMT_802_1X,
        )
        standin.seed_access_point(ssid=b"", strength=90, frequency=2437, flags=0, wpa_flags=0)
        standin.seed_access_point(
            ssid=b"bad-\xff-ssid",
            strength=20,
            frequency=2412,
            flags=0,
            wpa_flags=0,
            rsn_flags=0,
        )

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        client = NetworkHelper(helper.socket_path, timeout_s=5.0, scan_timeout_s=5.0)
        try:
            # 1. Initial status: Ethernet uplink with real IPv4 from aa{sv} AddressData
            st0 = await client.status()
            assert st0.uplink is not None
            assert st0.uplink.type == "ethernet"
            assert str(st0.uplink.ipv4_address) == "192.0.2.40"
            assert st0.wifi.enabled is True
            assert st0.wifi.country is None
            assert st0.last_trial is None

            # 2. update_wifi: set country (persisted to wifi-country), toggle off & back on
            radio_de = await client.update_wifi(network.UpdateWifiArgs(country="DE"))
            assert radio_de.country == "DE"
            assert (helper.state_dir / "wifi-country").read_text(encoding="utf-8") == "DE\n"

            radio_off = await client.update_wifi(
                network.UpdateWifiArgs(enabled=False, confirm=False)
            )
            assert radio_off.enabled is False
            radio_on = await client.update_wifi(network.UpdateWifiArgs(enabled=True))
            assert radio_on.enabled is True

            # 3. scan: deduplicated, hidden omitted, non-UTF-8 replaced, sorted by strength
            scan1 = await client.scan()
            assert [i.ssid for i in scan1.items] == [
                "forest-home",
                "open-meadow",
                "campus-8021x",
                "bad-\ufffd-ssid",
            ]
            assert [i.security for i in scan1.items] == ["personal", "open", "enterprise", "open"]
            assert [i.band for i in scan1.items] == ["5ghz", "2.4ghz", "6ghz", "2.4ghz"]
            assert all(not i.known for i in scan1.items)

            # Scan failure -> 503 network_unavailable (wire error.code == "internal")
            standin.state.fail_scan = True
            scan_err = await helper.call_op("scan")
            assert scan_err["ok"] is False
            assert scan_err["error"]["code"] == "internal"
            standin.state.fail_scan = False

            # 4. add_network (protected + open): stored with psk-flags=0, does not connect
            home = await client.add_network(
                network.AddNetworkArgs(
                    ssid="forest-home",
                    password=SecretStr("forest-secret-123"),
                    hidden=False,
                    priority=10,
                )
            )
            assert home.has_password is True
            assert home.active is False
            stored_rec = standin.find_profile_by_uuid(home.id)
            assert stored_rec is not None
            assert stored_rec.psk == "forest-secret-123"
            assert stored_rec.settings["802-11-wireless-security"]["psk-flags"].signature == "u"
            assert stored_rec.settings["802-11-wireless-security"]["psk-flags"].value == 0

            guest = await client.add_network(
                network.AddNetworkArgs(ssid="open-meadow", password=None, priority=0)
            )
            assert guest.has_password is False

            # list_networks returns priority order and hides Ethernet/VPN/bridge/AP
            known = await client.list_networks()
            assert [n.id for n in known.items] == [home.id, guest.id]

            # scan now marks both as known
            scan2 = await client.scan()
            by_ssid = {i.ssid: i for i in scan2.items}
            assert by_ssid["forest-home"].known is True
            assert by_ssid["open-meadow"].known is True
            assert by_ssid["campus-8021x"].known is False

            # 5. Non-Wi-Fi client profiles refused with not_found (404 on API client)
            for forbidden_id in ("eth-01", "vpn-01", "br-01", "ap-01", "missing-uuid"):
                for op_call in (
                    client.connect(forbidden_id),
                    client.update_network(
                        network.UpdateNetworkArgs(network_id=forbidden_id, priority=1)
                    ),
                    client.remove_network(
                        network.RemoveNetworkArgs(network_id=forbidden_id, confirm=True)
                    ),
                ):
                    with pytest.raises(ApiError) as caught:
                        await op_call
                    assert (caught.value.status, caught.value.code) == (404, "not_found")

            # 6. Inactive profile update in place (password -> open, hidden, priority)
            updated_guest = await client.update_network(
                network.UpdateNetworkArgs(
                    network_id=guest.id,
                    password=SecretStr("guest-secret-99"),
                    hidden=True,
                    priority=5,
                )
            )
            assert updated_guest.network is not None
            assert updated_guest.trial is None
            assert updated_guest.network.has_password is True
            assert updated_guest.network.hidden is True
            assert updated_guest.network.priority == 5

            opened_guest = await client.update_network(
                network.UpdateNetworkArgs(network_id=guest.id, password=None)
            )
            assert opened_guest.network is not None
            assert opened_guest.network.has_password is False

            # 7. connect under checkpoint (Wi-Fi device only; Ethernet stays up untouched)
            standin.state.next_activation = ActivationPlan(
                succeed=True, delay_s=0.15, ipv4_address="192.0.2.55"
            )
            trial = await client.connect(home.id)
            assert trial.outcome == "running"
            assert trial.network_id == home.id

            # Checkpoint scoped to Wi-Fi device only + DELETE_NEW_CONNECTIONS
            assert len(standin.state.checkpoints_created) == 1
            cp = standin.state.checkpoints_created[0]
            assert cp["devices"] == [standin.WIFI_DEV_PATH]
            assert cp["flags"] & NM_CHECKPOINT_FLAG_DELETE_NEW_CONNECTIONS

            # Writes refused with 409 conflict (trial_running); reads still succeed
            with pytest.raises(ApiError) as busy:
                await client.update_wifi(network.UpdateWifiArgs(country="AT"))
            assert (busy.value.status, busy.value.code) == (409, "conflict")
            assert (await client.list_networks()).items

            finished = await _poll_trial_finished(helper)
            assert finished["outcome"] == "connected"
            assert finished["reason"] is None
            assert len(standin.state.checkpoints_destroyed) == 1

            # Status shows Ethernet uplink AND active Wi-Fi link with real metrics
            st1 = await client.status()
            assert st1.uplink is not None and st1.uplink.type == "ethernet"
            assert st1.wifi.link is not None
            assert st1.wifi.link.network_id == home.id
            assert st1.wifi.link.ssid == "forest-home"
            assert st1.wifi.link.signal_percent == 82
            assert st1.wifi.link.band == "5ghz"
            assert st1.wifi.link.link_rate_bits_per_s == 433_000_000

            # 8. Unplug Ethernet -> Wi-Fi is now sole uplink -> last_uplink protection kicks in
            standin.state.ethernet_up = False
            with pytest.raises(ApiError) as err_off:
                await client.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=False))
            assert (err_off.value.status, err_off.value.code) == (409, "last_uplink")

            with pytest.raises(ApiError) as err_rm:
                await client.remove_network(
                    network.RemoveNetworkArgs(network_id=home.id, confirm=False)
                )
            assert (err_rm.value.status, err_rm.value.code) == (409, "last_uplink")

            # Inactive profile can still be removed without confirm
            await client.remove_network(
                network.RemoveNetworkArgs(network_id=guest.id, confirm=False)
            )
            assert standin.find_profile_by_uuid(guest.id) is None

            # 9. Active password update: failure rolls back & deletes replacement, old stays active
            standin.state.next_activation = ActivationPlan(
                succeed=False, delay_s=0.1, fail_reason=NM_DEVICE_STATE_REASON_NO_SECRETS
            )
            pw_fail = await client.update_network(
                network.UpdateNetworkArgs(
                    network_id=home.id, password=SecretStr("wrong-password-123")
                )
            )
            assert pw_fail.trial is not None
            assert pw_fail.trial.replaces_network_id == home.id
            bad_new_id = pw_fail.trial.network_id
            assert bad_new_id != home.id

            rb = await _poll_trial_finished(helper)
            assert rb["outcome"] == "rolled_back"
            assert rb["reason"] == "wrong_password"
            assert standin.find_profile_by_uuid(home.id) is not None
            assert standin.find_profile_by_uuid(bad_new_id) is None
            assert standin.state.active_wifi_uuid == home.id

            # 10. Active password update: success deletes old profile & activates replacement
            standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.1)
            pw_ok = await client.update_network(
                network.UpdateNetworkArgs(
                    network_id=home.id, password=SecretStr("new-good-password-456")
                )
            )
            assert pw_ok.trial is not None
            new_id = pw_ok.trial.network_id
            done = await _poll_trial_finished(helper)
            assert done["outcome"] == "connected"
            assert standin.find_profile_by_uuid(home.id) is None
            assert standin.find_profile_by_uuid(new_id) is not None
            assert standin.state.active_wifi_uuid == new_id

            # 11. Active non-password update (priority) succeeds in place without trial
            prio_ok = await client.update_network(
                network.UpdateNetworkArgs(network_id=new_id, priority=25)
            )
            assert prio_ok.network is not None
            assert prio_ok.network.priority == 25
            assert prio_ok.network.has_password is True

            # 12. confirm=true allows removing sole uplink and disabling Wi-Fi
            await client.remove_network(network.RemoveNetworkArgs(network_id=new_id, confirm=True))
            off = await client.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=True))
            assert off.enabled is False
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    async def test_update_wifi_answers_the_state_networkmanager_settles_on(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """NetworkManager shows the old radio state for a few reads after a write."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = True
        standin.state.wireless_lag_reads = 3
        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        client = NetworkHelper(helper.socket_path, timeout_s=5.0, scan_timeout_s=5.0)
        try:
            off = await client.update_wifi(network.UpdateWifiArgs(enabled=False))
            assert off.enabled is False
            on = await client.update_wifi(network.UpdateWifiArgs(enabled=True))
            assert on.enabled is True

            # A radio that never follows (a hardware switch) is reported as it is, in time.
            standin.state.wireless_lag_reads = 1_000_000
            stuck = await client.update_wifi(network.UpdateWifiArgs(enabled=False))
            assert stuck.enabled is True
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    @pytest.mark.parametrize(
        ("nm_reason", "expected_reason"),
        [
            (NM_DEVICE_STATE_REASON_NO_SECRETS, "wrong_password"),
            (NM_DEVICE_STATE_REASON_SUPPLICANT_DISCONNECT, "wrong_password"),
            (NM_DEVICE_STATE_REASON_SSID_NOT_FOUND, "not_in_reach"),
            (NM_DEVICE_STATE_REASON_IP_CONFIG_UNAVAILABLE, "no_address"),
            (NM_DEVICE_STATE_REASON_DHCP_START_FAILED, "no_address"),
            (NM_DEVICE_STATE_REASON_DHCP_ERROR, "no_address"),
            (NM_DEVICE_STATE_REASON_DHCP_FAILED, "no_address"),
        ],
        ids=[
            "no_secrets",
            "supplicant_disconnect",
            "ssid_not_found",
            "ip_config_unavailable",
            "dhcp_start_failed",
            "dhcp_error",
            "dhcp_failed",
        ],
    )
    async def test_connect_failure_reasons_map_through_dbus(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
        nm_reason: int,
        expected_reason: str,
    ) -> None:
        work_dir, daemon, standin = nm_env
        target_id = standin.seed_wifi_profile(ssid="target-net", password="example-password")
        standin.state.next_activation = ActivationPlan(
            succeed=False, delay_s=0.05, fail_reason=nm_reason
        )

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            resp = await helper.call_op("connect", {"network_id": target_id})
            assert resp["ok"] is True
            assert resp["result"]["outcome"] == "running"
            finished = await _poll_trial_finished(helper)
            assert finished["outcome"] == "rolled_back"
            assert finished["reason"] == expected_reason
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    async def test_update_preserves_unknown_nm_settings_variants(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """Updating priority/hidden preserves untouched NM settings with original Variant types."""
        work_dir, daemon, standin = nm_env
        dbus_fast, _aio, _svc, _err = load_dbus_fast()
        variant = dbus_fast.Variant
        pid = standin.seed_wifi_profile(
            ssid="extra-props-net",
            password="example-password",
            priority=5,
            timestamp=1_700_000_000,
            extra_settings={
                "connection": {
                    "interface-name": variant("s", "wlan0"),
                    "permissions": variant("as", ["user:operator:"]),
                }
            },
        )
        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            resp = await helper.call_op("update_network", {"network_id": pid, "priority": 42})
            assert resp["ok"] is True
            assert resp["result"]["network"]["priority"] == 42
            rec = standin.find_profile_by_uuid(pid)
            assert rec is not None
            assert rec.settings["connection"]["timestamp"].signature == "t"
            assert rec.settings["connection"]["timestamp"].value == 1_700_000_000
            assert rec.settings["connection"]["interface-name"].value == "wlan0"
            assert rec.settings["connection"]["permissions"].signature == "as"
            assert rec.psk == "example-password"
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    async def test_active_password_change_copies_all_stored_settings_with_dbus_types(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """R2: active password change copies all stored settings and strips NM metadata/802-1x."""
        work_dir, daemon, standin = nm_env
        dbus_fast, _aio, _svc, _err = load_dbus_fast()
        variant = dbus_fast.Variant
        old_pw = "old-secret-canary-42"
        new_pw = "new-secret-canary-99"
        old_id = standin.seed_wifi_profile(
            ssid="static-ip-net",
            password=old_pw,
            hidden=True,
            priority=10,
            timestamp=1_700_000_000,
            autoconnect=False,
            active=True,
            extra_settings={
                "connection": {
                    "interface-name": variant("s", "wlan0"),
                    "permissions": variant("as", ["user:operator:"]),
                    "metered": variant("i", 1),
                },
                "802-11-wireless": {
                    "seen-bssids": variant("as", ["02:00:00:00:00:01"]),
                    "powersave": variant("u", 2),
                    "assigned-mac-address": variant("s", "preserve"),
                },
                "802-1x": {
                    "eap": variant("as", ["peap"]),
                    "identity": variant("s", "station-user"),
                },
                "ipv4": {
                    "method": variant("s", "manual"),
                    "address-data": variant(
                        "aa{sv}",
                        [
                            {
                                "address": variant("s", "192.0.2.50"),
                                "prefix": variant("u", 24),
                            }
                        ],
                    ),
                    "gateway": variant("s", "192.0.2.1"),
                    "dns": variant("au", [0x350200C0]),
                    "dns-search": variant("as", ["example.invalid"]),
                    "route-metric": variant("x", 600),
                },
                "ipv6": {
                    "method": variant("s", "disabled"),
                },
                "user": {
                    "data": variant("a{ss}", {"silvasonic.note": "keep-me"}),
                },
            },
        )
        standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.05)

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            resp = await helper.call_op(
                "update_network",
                {"network_id": old_id, "password": new_pw},
            )
            assert resp["ok"] is True
            assert old_pw not in json.dumps(resp)
            assert new_pw not in json.dumps(resp)
            new_id = resp["result"]["trial"]["network_id"]
            assert new_id != old_id

            final = await _poll_trial_finished(helper, timeout_s=6.0)
            assert final["outcome"] == "connected"
            assert final["reason"] is None

            assert standin.find_profile_by_uuid(old_id) is None
            rec = standin.find_profile_by_uuid(new_id)
            assert rec is not None

            # Never asked NetworkManager for the old secret
            assert not any(method == "GetSecrets" for _, method in standin.state.method_log)

            # New UUID + security section
            assert rec.settings["connection"]["uuid"] == variant("s", new_id)
            assert rec.settings["802-11-wireless-security"]["key-mgmt"] == variant("s", "wpa-psk")
            assert rec.settings["802-11-wireless-security"]["psk-flags"] == variant("u", 0)
            assert rec.psk == new_pw

            # Stripped NM-owned metadata and 802-1x
            assert "timestamp" not in rec.settings["connection"]
            assert "seen-bssids" not in rec.settings["802-11-wireless"]
            assert "802-1x" not in rec.settings

            # Preserved settings with exact D-Bus Variant signatures and values
            assert rec.settings["connection"]["autoconnect"] == variant("b", False)
            assert rec.settings["connection"]["autoconnect-priority"] == variant("i", 10)
            assert rec.settings["connection"]["interface-name"] == variant("s", "wlan0")
            assert rec.settings["connection"]["permissions"] == variant("as", ["user:operator:"])
            assert rec.settings["connection"]["metered"] == variant("i", 1)
            assert rec.settings["802-11-wireless"]["hidden"] == variant("b", True)
            assert rec.settings["802-11-wireless"]["powersave"] == variant("u", 2)
            assert rec.settings["802-11-wireless"]["assigned-mac-address"] == variant(
                "s", "preserve"
            )
            assert rec.settings["ipv4"]["method"] == variant("s", "manual")
            assert rec.settings["ipv4"]["address-data"].signature == "aa{sv}"
            assert rec.settings["ipv4"]["address-data"].value == [
                {"address": variant("s", "192.0.2.50"), "prefix": variant("u", 24)}
            ]
            assert rec.settings["ipv4"]["gateway"] == variant("s", "192.0.2.1")
            assert rec.settings["ipv4"]["dns"] == variant("au", [0x350200C0])
            assert rec.settings["ipv4"]["dns-search"] == variant("as", ["example.invalid"])
            assert rec.settings["ipv4"]["route-metric"] == variant("x", 600)
            assert rec.settings["ipv6"]["method"] == variant("s", "disabled")
            assert rec.settings["user"]["data"] == variant("a{ss}", {"silvasonic.note": "keep-me"})
        finally:
            result = await helper.stop()
            assert result.returncode == 0
            assert old_pw not in result.stdout and old_pw not in result.stderr
            assert new_pw not in result.stdout and new_pw not in result.stderr

    async def test_active_password_change_to_null_removes_security_and_keeps_other_settings(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """R2: setting password=null on active profile drops security/802-1x and keeps settings."""
        work_dir, daemon, standin = nm_env
        dbus_fast, _aio, _svc, _err = load_dbus_fast()
        variant = dbus_fast.Variant
        old_id = standin.seed_wifi_profile(
            ssid="open-upgrade-net",
            password="old-secret-canary-77",
            hidden=True,
            priority=10,
            timestamp=1_700_000_000,
            autoconnect=False,
            active=True,
            extra_settings={
                "connection": {
                    "interface-name": variant("s", "wlan0"),
                    "permissions": variant("as", ["user:operator:"]),
                },
                "802-11-wireless": {
                    "seen-bssids": variant("as", ["02:00:00:00:00:02"]),
                },
                "802-1x": {
                    "eap": variant("as", ["tls"]),
                    "identity": variant("s", "station-user"),
                },
                "ipv4": {
                    "method": variant("s", "manual"),
                    "address-data": variant(
                        "aa{sv}",
                        [{"address": variant("s", "192.0.2.60"), "prefix": variant("u", 24)}],
                    ),
                    "gateway": variant("s", "192.0.2.1"),
                    "dns": variant("au", [0x350200C0]),
                },
                "user": {
                    "data": variant("a{ss}", {"silvasonic.note": "open-keep"}),
                },
            },
        )
        standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.05)

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            resp = await helper.call_op(
                "update_network",
                {"network_id": old_id, "password": None, "priority": 3, "hidden": False},
            )
            assert resp["ok"] is True
            new_id = resp["result"]["trial"]["network_id"]
            assert new_id != old_id

            final = await _poll_trial_finished(helper, timeout_s=6.0)
            assert final["outcome"] == "connected"
            assert standin.find_profile_by_uuid(old_id) is None

            rec = standin.find_profile_by_uuid(new_id)
            assert rec is not None
            assert not any(method == "GetSecrets" for _, method in standin.state.method_log)
            assert "802-11-wireless-security" not in rec.settings
            assert rec.psk is None
            assert "802-1x" not in rec.settings
            assert "timestamp" not in rec.settings["connection"]
            assert "seen-bssids" not in rec.settings["802-11-wireless"]
            assert rec.settings["connection"]["autoconnect"] == variant("b", False)
            assert rec.settings["connection"]["autoconnect-priority"] == variant("i", 3)
            assert rec.settings["802-11-wireless"]["hidden"] == variant("b", False)
            assert rec.settings["connection"]["interface-name"] == variant("s", "wlan0")
            assert rec.settings["connection"]["permissions"] == variant("as", ["user:operator:"])
            assert rec.settings["ipv4"]["method"] == variant("s", "manual")
            assert rec.settings["ipv4"]["gateway"] == variant("s", "192.0.2.1")
            assert rec.settings["ipv4"]["dns"] == variant("au", [0x350200C0])
            assert rec.settings["user"]["data"] == variant(
                "a{ss}", {"silvasonic.note": "open-keep"}
            )
        finally:
            result = await helper.stop()
            assert result.returncode == 0
            assert "old-secret-canary-77" not in result.stdout
            assert "old-secret-canary-77" not in result.stderr

    async def test_trial_rolls_back_after_short_timeout_and_persists_state_file(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        work_dir, daemon, standin = nm_env
        old_id = standin.seed_wifi_profile(
            ssid="stable-net", password="stable-password-1", active=True
        )
        standin.state.next_activation = ActivationPlan(hang=True)

        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "1"},
        )
        await helper.start()
        try:
            resp = await helper.call_op(
                "update_network",
                {"network_id": old_id, "password": "hanging-password-99"},
            )
            assert resp["ok"] is True
            new_id = resp["result"]["trial"]["network_id"]

            finished = await _poll_trial_finished(helper, timeout_s=6.0)
            assert finished["outcome"] == "rolled_back"
            assert finished["reason"] == "timeout"
            assert finished["finished_at"] is not None
            assert standin.state.active_wifi_uuid == old_id
            assert standin.find_profile_by_uuid(new_id) is None

            # Trial state file persists across a clean restart
            assert helper.state_path.is_file()
            assert stat.S_IMODE(os.stat(helper.state_path).st_mode) == 0o600
        finally:
            result = await helper.stop()
            assert result.returncode == 0

        # Restart fresh helper pointing at the same state file -> status retains last_trial
        helper2 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            state_dir=helper.state_dir,
            state_path=helper.state_path,
        )
        await helper2.start()
        try:
            st = await helper2.call_op("status")
            assert st["ok"] is True
            assert st["result"]["last_trial"]["outcome"] == "rolled_back"
            assert st["result"]["last_trial"]["reason"] == "timeout"
        finally:
            result2 = await helper2.stop()
            assert result2.returncode == 0

    async def test_helper_killed_during_trial_recovers_after_nm_autonomous_rollback(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        work_dir, daemon, standin = nm_env
        old_id = standin.seed_wifi_profile(
            ssid="stable-net", password="stable-password-1", active=True
        )
        standin.state.next_activation = ActivationPlan(hang=True)

        helper1 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "1"},
        )
        await helper1.start()
        resp = await helper1.call_op(
            "update_network",
            {"network_id": old_id, "password": "candidate-password-1"},
        )
        assert resp["ok"] is True
        new_id = resp["result"]["trial"]["network_id"]

        # Trial file on disk records "running" before crash
        disk_before = json.loads(helper1.state_path.read_text(encoding="utf-8"))
        assert disk_before["outcome"] == "running"
        assert disk_before["finished_at"] is None

        # Hard-kill helper mid-trial (SIGKILL)
        killed = await helper1.stop(sig=signal.SIGKILL)
        assert killed.returncode == -signal.SIGKILL

        # NetworkManager stand-in rolls back autonomously after its 1 s checkpoint timer
        deadline = asyncio.get_running_loop().time() + 5.0
        while not standin.state.auto_rolled_back:
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("Stand-in checkpoint timer did not roll back autonomously")
            await asyncio.sleep(0.05)
        assert standin.state.active_wifi_uuid == old_id
        assert standin.find_profile_by_uuid(new_id) is None

        # Restart helper -> cleans up leftover socket, recovers last_trial.json, accepts writes
        helper2 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            state_dir=helper1.state_dir,
            state_path=helper1.state_path,
            socket_path=helper1.socket_path,
        )
        await helper2.start()
        try:
            trial = await _poll_trial_finished(helper2, timeout_s=6.0)
            assert trial["outcome"] == "rolled_back"
            assert trial["reason"] == "timeout"
            assert trial["finished_at"] is not None

            # Not stuck in trial_running: writes work immediately
            added = await helper2.call_op("add_network", {"ssid": "after-crash-net"})
            assert added["ok"] is True
        finally:
            result2 = await helper2.stop()
            assert result2.returncode == 0

    async def test_restart_while_nm_checkpoint_active_preserves_trial_lock(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """Restarting while NM's checkpoint is still live must keep trial_running until rollback."""
        work_dir, daemon, standin = nm_env
        standin.seed_wifi_profile(ssid="stable-net", password="stable-password-1", active=True)
        target_id = standin.seed_wifi_profile(ssid="candidate-net", password="candidate-password-1")
        standin.state.next_activation = ActivationPlan(hang=True)

        helper1 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "30"},
        )
        await helper1.start()
        resp = await helper1.call_op("connect", {"network_id": target_id})
        assert resp["ok"] is True
        assert resp["result"]["outcome"] == "running"

        # Kill helper1 immediately while NM's 30 s checkpoint is still active
        killed = await helper1.stop(sig=signal.SIGKILL)
        assert killed.returncode == -signal.SIGKILL
        assert len(standin.state.checkpoints) == 1

        # Restart immediately BEFORE NetworkManager rolls back
        helper2 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            state_dir=helper1.state_dir,
            state_path=helper1.state_path,
            socket_path=helper1.socket_path,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "30"},
        )
        await helper2.start()
        try:
            assert len(standin.state.checkpoints) == 1
            st_live = await helper2.call_op("status")
            assert st_live["ok"] is True
            assert st_live["result"]["last_trial"]["outcome"] == "running"

            # Write lock must remain active while NM checkpoint lives (prevents profile deletion!)
            add_blocked = await helper2.call_op("add_network", {"ssid": "must-not-vanish"})
            assert add_blocked["ok"] is False
            assert add_blocked["error"]["code"] == "trial_running"

            conn_blocked = await helper2.call_op("connect", {"network_id": target_id})
            assert conn_blocked["ok"] is False
            assert conn_blocked["error"]["code"] == "trial_running"

            # Trigger NM's autonomous rollback deterministically and let helper2 settle
            standin.trigger_checkpoint_rollback()
            finished = await _poll_trial_finished(helper2, timeout_s=10.0)
            assert finished["outcome"] == "rolled_back"
            assert finished["reason"] == "timeout"
            assert finished["finished_at"] is not None
            assert standin.state.checkpoints == {}

            # Now writes succeed and survive because no checkpoint is active
            added = await helper2.call_op("add_network", {"ssid": "kept-after-rollback"})
            assert added["ok"] is True
            assert standin.find_profile_by_uuid(added["result"]["id"]) is not None
        finally:
            result2 = await helper2.stop()
            assert result2.returncode == 0

    async def test_restart_mid_password_update_while_activating_keeps_old_profile_and_rolls_back(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """Restart while replacement is ACTIVATING must not commit or delete old profile."""
        work_dir, daemon, standin = nm_env
        old_id = standin.seed_wifi_profile(
            ssid="household-wifi", password="working-password-1", active=True
        )
        standin.state.next_activation = ActivationPlan(hang=True)

        helper1 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "30"},
        )
        await helper1.start()
        upd = await helper1.call_op(
            "update_network",
            {"network_id": old_id, "password": "mistyped-password-2"},
        )
        assert upd["ok"] is True
        new_id = upd["result"]["trial"]["network_id"]
        assert new_id != old_id
        assert standin.state.active_wifi_uuid == new_id

        # Kill helper1 while replacement is still ACTIVATING (State=1, no IPv4)
        killed = await helper1.stop(sig=signal.SIGKILL)
        assert killed.returncode == -signal.SIGKILL

        # Restart helper2 while checkpoint is still live and replacement is still activating
        helper2 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            state_dir=helper1.state_dir,
            state_path=helper1.state_path,
            socket_path=helper1.socket_path,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "30"},
        )
        await helper2.start()
        try:
            # Must stay running, keep the checkpoint alive, and NEVER delete the working profile
            st = await helper2.call_op("status")
            assert st["ok"] is True
            assert st["result"]["last_trial"]["outcome"] == "running"
            assert len(standin.state.checkpoints) == 1
            assert standin.state.checkpoints_destroyed == []
            assert standin.find_profile_by_uuid(old_id) is not None

            # Fire NM rollback deterministically: old profile stays active, mistyped one deleted
            standin.trigger_checkpoint_rollback()
            finished = await _poll_trial_finished(helper2, timeout_s=10.0)
            assert finished["outcome"] == "rolled_back"
            assert finished["reason"] == "timeout"
            assert standin.find_profile_by_uuid(old_id) is not None
            assert standin.find_profile_by_uuid(new_id) is None
            assert standin.state.active_wifi_uuid == old_id
        finally:
            res2 = await helper2.stop()
            assert res2.returncode == 0

    async def test_recovery_ignores_and_preserves_foreign_ethernet_checkpoint(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """A foreign checkpoint on Ethernet must not hold a Wi-Fi trial running or be destroyed."""
        work_dir, daemon, standin = nm_env
        target_id = standin.seed_wifi_profile(
            ssid="already-connected", password="example-password", active=True
        )
        foreign_cp = standin.seed_foreign_checkpoint(devices=[standin.ETH_DEV_PATH])

        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "5"},
        )
        helper.state_dir.mkdir(parents=True, exist_ok=True)
        helper.state_path.write_text(
            json.dumps(
                {
                    "network_id": target_id,
                    "replaces_network_id": None,
                    "ssid": "already-connected",
                    "outcome": "running",
                    "reason": None,
                    "started_at": "2026-12-26T20:00:00Z",
                    "finished_at": None,
                }
            ),
            encoding="utf-8",
        )
        await helper.start()
        try:
            # No Wi-Fi checkpoint exists -> resolved promptly as connected
            trial = await _poll_trial_finished(helper, timeout_s=6.0)
            assert trial["outcome"] == "connected"
            # Foreign Ethernet checkpoint MUST remain intact
            assert foreign_cp in standin.state.checkpoints
            assert foreign_cp not in standin.state.checkpoints_destroyed
        finally:
            res = await helper.stop()
            assert res.returncode == 0

    async def test_recovery_keeps_old_profile_when_checkpoint_expires_on_destroy(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """Decision 2: failed CheckpointDestroy in recovery must keep old profile & roll back."""
        work_dir, daemon, standin = nm_env
        old_id = standin.seed_wifi_profile(
            ssid="household-wifi", password="working-password", active=True
        )
        standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.7)

        helper1 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "5"},
        )
        await helper1.start()
        upd = await helper1.call_op(
            "update_network", {"network_id": old_id, "password": "new-password-1"}
        )
        assert upd["ok"] is True
        new_id = upd["result"]["trial"]["network_id"]
        assert (await helper1.stop(sig=signal.SIGKILL)).returncode == -signal.SIGKILL

        # Simulate checkpoint expiring right as recovery tries CheckpointDestroy
        standin.state.fail_next_checkpoint_destroy_with_rollback = True
        helper2 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            state_dir=helper1.state_dir,
            state_path=helper1.state_path,
            socket_path=helper1.socket_path,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "5"},
        )
        await helper2.start()
        try:
            final = await _poll_trial_finished(helper2, timeout_s=8.0)
            assert final["outcome"] == "rolled_back"
            assert standin.find_profile_by_uuid(old_id) is not None
            assert standin.find_profile_by_uuid(new_id) is None
            assert standin.state.active_wifi_uuid == old_id
        finally:
            assert (await helper2.stop()).returncode == 0

    async def test_normal_trial_keeps_old_profile_when_checkpoint_expires_on_destroy(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """Decision 2 control: same destroy-expiry race on normal path keeps old profile."""
        work_dir, daemon, standin = nm_env
        old_id = standin.seed_wifi_profile(
            ssid="household-wifi", password="working-password", active=True
        )
        standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.3)

        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "5"},
        )
        await helper.start()
        try:
            upd = await helper.call_op(
                "update_network", {"network_id": old_id, "password": "new-password-1"}
            )
            assert upd["ok"] is True
            new_id = upd["result"]["trial"]["network_id"]
            standin.state.fail_next_checkpoint_destroy_with_rollback = True

            final = await _poll_trial_finished(helper, timeout_s=8.0)
            assert final["outcome"] == "rolled_back"
            assert standin.find_profile_by_uuid(old_id) is not None
            assert standin.find_profile_by_uuid(new_id) is None
            assert standin.state.active_wifi_uuid == old_id
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_restart_between_checkpoint_commit_and_old_profile_removal_completes_cleanup(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """Decision 2: restart after checkpoint commit removes old profile and records connected."""
        work_dir, daemon, standin = nm_env
        old_id = standin.seed_wifi_profile(
            ssid="household-wifi", password="old-password-1", active=False
        )
        new_id = standin.seed_wifi_profile(
            ssid="household-wifi", password="new-password-2", active=True
        )
        # Checkpoint already destroyed (no live checkpoints), new profile connected,
        # but helper died before deleting old_id and updating last_trial.json.
        assert standin.state.checkpoints == {}

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        helper.state_dir.mkdir(parents=True, exist_ok=True)
        helper.state_path.write_text(
            json.dumps(
                {
                    "network_id": new_id,
                    "replaces_network_id": old_id,
                    "ssid": "household-wifi",
                    "outcome": "running",
                    "reason": None,
                    "started_at": datetime.now(UTC).isoformat(),
                    "finished_at": None,
                }
            ),
            encoding="utf-8",
        )
        await helper.start()
        try:
            final = await _poll_trial_finished(helper, timeout_s=6.0)
            assert final["outcome"] == "connected"
            assert standin.find_profile_by_uuid(old_id) is None
            assert standin.find_profile_by_uuid(new_id) is not None
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_trial_and_recovery_survive_vanished_active_connection_and_profile(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """Finding 1: vanished active connections and profiles must not break trials or recovery."""
        work_dir, daemon, standin = nm_env
        old_id = standin.seed_wifi_profile(
            ssid="resilient-trial", password="old-password-1", active=False
        )
        target_id = standin.seed_wifi_profile(ssid="resilient-trial", password="example-password")
        standin.seed_vanished_active_connection()
        standin.seed_vanished_profile()
        standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.05)

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            conn = await helper.call_op("connect", {"network_id": target_id})
            assert conn["ok"] is True
            final = await _poll_trial_finished(helper, timeout_s=6.0)
            assert final["outcome"] == "connected"
            assert final["reason"] is None
        finally:
            assert (await helper.stop()).returncode == 0

        # Recovery with vanished active connection & vanished profile still sees target_id
        # connected and removes replaces_network_id.
        helper2 = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        helper2.state_dir.mkdir(parents=True, exist_ok=True)
        helper2.state_path.write_text(
            json.dumps(
                {
                    "network_id": target_id,
                    "replaces_network_id": old_id,
                    "ssid": "resilient-trial",
                    "outcome": "running",
                    "reason": None,
                    "started_at": datetime.now(UTC).isoformat(),
                    "finished_at": None,
                }
            ),
            encoding="utf-8",
        )
        await helper2.start()
        try:
            final2 = await _poll_trial_finished(helper2, timeout_s=6.0)
            assert final2["outcome"] == "connected"
            assert standin.find_profile_by_uuid(old_id) is None
        finally:
            assert (await helper2.stop()).returncode == 0

    async def test_open_setup_access_point_is_no_uplink_to_guard(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """The station's own access point is no client connection: no ``confirm`` is needed."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = False
        standin.seed_non_wifi_profile(
            profile_uuid="setup-ap",
            connection_type="802-11-wireless",
            mode="ap",
            ssid="Silvasonic-0001",
        )
        standin.state.active_ap_uuid = "setup-ap"

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            st = await helper.call_op("status")
            assert st["ok"] is True
            assert st["result"]["wifi"]["access_point_open"] is True

            off = await helper.call_op("update_wifi", {"enabled": False, "confirm": False})
            assert off["ok"] is True
            assert off["result"]["enabled"] is False
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_last_uplink_guards_wifi_without_default_route_and_while_activating(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """R3: disabling Wi-Fi and removing its profile need confirm while Wi-Fi is up/joining."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = False
        standin.state.wifi_has_default_route = False
        pid1 = standin.seed_wifi_profile(
            ssid="no-route-active", password="example-password", active=True
        )

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            # 1. Connected without default route, Ethernet down -> both refused without confirm
            st = await helper.call_op("status")
            assert st["ok"] is True
            assert st["result"]["uplink"] is None
            assert st["result"]["wifi"]["link"]["network_id"] == pid1

            off_refused = await helper.call_op("update_wifi", {"enabled": False, "confirm": False})
            assert off_refused["ok"] is False
            assert off_refused["error"]["code"] == "last_uplink"
            assert standin.state.wireless_enabled is True

            rm_refused = await helper.call_op(
                "remove_network", {"network_id": pid1, "confirm": False}
            )
            assert rm_refused["ok"] is False
            assert rm_refused["error"]["code"] == "last_uplink"
            assert standin.find_profile_by_uuid(pid1) is not None

            # With Ethernet up, switching off goes through without confirm
            standin.state.ethernet_up = True
            off_eth = await helper.call_op("update_wifi", {"enabled": False, "confirm": False})
            assert off_eth["ok"] is True
            assert off_eth["result"]["enabled"] is False

            # With confirm=true and Ethernet down, removing goes through
            standin.state.ethernet_up = False
            standin.complete_activation(pid1, has_default_route=False, gateway="")
            standin.state.wireless_enabled = True
            rm_confirmed = await helper.call_op(
                "remove_network", {"network_id": pid1, "confirm": True}
            )
            assert rm_confirmed["ok"] is True
            assert standin.find_profile_by_uuid(pid1) is None

            # 2. Being connected (ACTIVATING, State=1), Ethernet down -> both refused
            pid2 = standin.seed_wifi_profile(
                ssid="activating-net-1", password="example-password", activating=True
            )
            off_act = await helper.call_op("update_wifi", {"enabled": False, "confirm": False})
            assert off_act["ok"] is False
            assert off_act["error"]["code"] == "last_uplink"
            assert standin.state.wireless_enabled is True

            rm_act = await helper.call_op("remove_network", {"network_id": pid2, "confirm": False})
            assert rm_act["ok"] is False
            assert rm_act["error"]["code"] == "last_uplink"
            assert standin.find_profile_by_uuid(pid2) is not None

            # With Ethernet up, removing activating profile goes through without confirm
            standin.state.ethernet_up = True
            rm_act_eth = await helper.call_op(
                "remove_network", {"network_id": pid2, "confirm": False}
            )
            assert rm_act_eth["ok"] is True
            assert standin.find_profile_by_uuid(pid2) is None

            # With confirm=true and Ethernet down, both go through while activating
            standin.state.ethernet_up = False
            pid3 = standin.seed_wifi_profile(
                ssid="activating-net-2", password="example-password", activating=True
            )
            rm_act_confirm = await helper.call_op(
                "remove_network", {"network_id": pid3, "confirm": True}
            )
            assert rm_act_confirm["ok"] is True

            standin.seed_wifi_profile(
                ssid="activating-net-3", password="example-password", activating=True
            )
            off_act_confirm = await helper.call_op(
                "update_wifi", {"enabled": False, "confirm": True}
            )
            assert off_act_confirm["ok"] is True
            assert off_act_confirm["result"]["enabled"] is False
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_status_reads_device_metered_for_ethernet_and_wifi_and_keeps_connected_at_null(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """R4: uplink.metered tracks Device.Metered (yes/guess-yes); connected_at stays null."""
        work_dir, daemon, standin = nm_env
        standin.seed_wifi_profile(
            ssid="metered-wifi", password="example-password", active=True, ipv4="192.0.2.55"
        )
        # Keep root NetworkManager.Metered=NO so tests prove Device.Metered is read.
        standin.state.metered = NM_METERED_NO

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            cases = [
                (NM_METERED_UNKNOWN, False),
                (NM_METERED_YES, True),
                (NM_METERED_NO, False),
                (NM_METERED_GUESS_YES, True),
                (NM_METERED_GUESS_NO, False),
            ]
            # 1. Ethernet uplink
            standin.state.ethernet_up = True
            for nm_val, expected in cases:
                standin.state.ethernet_metered = nm_val
                st = await helper.call_op("status")
                assert st["ok"] is True
                uplink = st["result"]["uplink"]
                assert uplink["type"] == "ethernet"
                assert uplink["metered"] is expected
                assert uplink["connected_at"] is None

            # 2. Wi-Fi uplink
            standin.state.ethernet_up = False
            for nm_val, expected in cases:
                standin.state.wifi_metered = nm_val
                st = await helper.call_op("status")
                assert st["ok"] is True
                uplink = st["result"]["uplink"]
                assert uplink["type"] == "wifi"
                assert uplink["metered"] is expected
                assert uplink["connected_at"] is None
                assert st["result"]["wifi"]["link"]["connected_at"] is None
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_normal_trial_retries_transient_device_type_error(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """A transient DeviceType error inside wait_for_wifi_activation must retry, not abort."""
        work_dir, daemon, standin = nm_env
        target_id = standin.seed_wifi_profile(ssid="retry-dev-type", password="example-password")
        standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.05)
        # 1st DeviceType read = create_wifi_checkpoint, 2nd = activate_wifi_profile,
        # 3rd = wait_for_wifi_activation (must retry instead of returning not_in_reach).
        standin.fail_next_property_read(
            NM_DEVICE_IFACE,
            "DeviceType",
            error_name="org.freedesktop.DBus.Error.LimitsExceeded",
            skip_first=2,
        )

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            conn = await helper.call_op("connect", {"network_id": target_id})
            assert conn["ok"] is True
            final = await _poll_trial_finished(helper, timeout_s=6.0)
            assert final["outcome"] == "connected"
            assert final["reason"] is None
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_trial_without_default_route_rolls_back_per_adr_0048(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """ADR-0048 §2.4 requires an IPv4 address and a default route."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = False
        target_id = standin.seed_wifi_profile(ssid="no-gateway-net", password="example-password")
        standin.state.next_activation = ActivationPlan(
            succeed=True,
            delay_s=0.05,
            ipv4_address="192.0.2.55",
            has_default_route=False,
        )

        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "1"},
        )
        await helper.start()
        try:
            conn = await helper.call_op("connect", {"network_id": target_id})
            assert conn["ok"] is True
            final = await _poll_trial_finished(helper, timeout_s=10.0)
            assert final["outcome"] == "rolled_back"
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_router_of_the_network_before_does_not_count_for_the_new_one(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """Right after a switch ``IP4Config`` still shows the address and router left behind."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = False
        target_id = standin.seed_wifi_profile(ssid="no-router-net", password="example-password")
        standin.state.next_activation = ActivationPlan(
            succeed=True,
            delay_s=0.05,
            ipv4_address="192.0.2.64",
            has_default_route=False,
            previous_ip4_config=("198.51.100.64", "198.51.100.1"),
        )

        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "3"},
        )
        await helper.start()
        try:
            conn = await helper.call_op("connect", {"network_id": target_id})
            assert conn["ok"] is True
            final = await _poll_trial_finished(helper, timeout_s=10.0)
            assert (final["outcome"], final["reason"]) == ("rolled_back", "timeout")
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_trial_with_ethernet_up_succeeds_when_wifi_has_gateway(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """With Ethernet carrying the default route, a Wi-Fi trial with a gateway succeeds."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = True
        with_gw_id = standin.seed_wifi_profile(ssid="eth-up-with-gw", password="example-password")
        standin.state.next_activation = ActivationPlan(
            succeed=True,
            delay_s=0.05,
            ipv4_address="192.0.2.55",
            has_default_route=True,
            gateway="192.0.2.1",
        )

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            conn = await helper.call_op("connect", {"network_id": with_gw_id})
            assert conn["ok"] is True
            final = await _poll_trial_finished(helper, timeout_s=10.0)
            assert final["outcome"] == "connected"
            assert final["reason"] is None
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_trial_with_ethernet_up_without_wifi_gateway_rolls_back(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """With Ethernet carrying the default route, a Wi-Fi trial without a gateway rolls back."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = True
        no_gw_id = standin.seed_wifi_profile(ssid="eth-up-no-gw", password="example-password")
        standin.state.next_activation = ActivationPlan(
            succeed=True,
            delay_s=0.05,
            ipv4_address="192.0.2.56",
            has_default_route=False,
            gateway="",
        )

        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "1"},
        )
        await helper.start()
        try:
            conn = await helper.call_op("connect", {"network_id": no_gw_id})
            assert conn["ok"] is True
            final = await _poll_trial_finished(helper, timeout_s=10.0)
            assert final["outcome"] == "rolled_back"
            assert final["reason"] == "timeout"
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_trial_succeeds_when_active_connection_is_default_without_gateway(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """An active connection marked Default=true counts as routed even without a gateway."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = False
        target_id = standin.seed_wifi_profile(ssid="default-no-gw", password="example-password")
        standin.state.next_activation = ActivationPlan(
            succeed=True,
            delay_s=0.05,
            ipv4_address="192.0.2.55",
            has_default_route=True,
            gateway="",
        )

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            conn = await helper.call_op("connect", {"network_id": target_id})
            assert conn["ok"] is True
            final = await _poll_trial_finished(helper, timeout_s=15.0)
            assert final["outcome"] == "connected"
            assert final["reason"] is None
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_recovery_without_default_route_waits_and_rolls_back(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """After restart, activated Wi-Fi with IPv4 but no default route must not commit."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = False
        old_id = standin.seed_wifi_profile(
            ssid="stable-net", password="stable-password-1", active=True
        )
        target_id = standin.seed_wifi_profile(
            ssid="no-route-candidate", password="candidate-password-1"
        )
        standin.state.next_activation = ActivationPlan(hang=True)

        helper1 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "30"},
        )
        await helper1.start()
        started = await helper1.call_op("connect", {"network_id": target_id})
        assert started["ok"] is True
        assert (await helper1.stop(sig=signal.SIGKILL)).returncode == -signal.SIGKILL

        # Candidate finishes activation with IPv4, but has no default route and no gateway.
        standin.complete_activation(
            target_id,
            ipv4_address="192.0.2.55",
            has_default_route=False,
            gateway="",
        )

        helper2 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            state_dir=helper1.state_dir,
            state_path=helper1.state_path,
            socket_path=helper1.socket_path,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "30"},
        )
        await helper2.start()
        try:
            await asyncio.sleep(0.6)
            st = await helper2.call_op("status")
            assert st["ok"] is True
            assert st["result"]["last_trial"]["outcome"] == "running"
            assert len(standin.state.checkpoints) == 1
            assert standin.state.checkpoints_destroyed == []

            blocked = await helper2.call_op("add_network", {"ssid": "must-stay-locked"})
            assert blocked["ok"] is False
            assert blocked["error"]["code"] == "trial_running"

            standin.trigger_checkpoint_rollback()
            final = await _poll_trial_finished(helper2, timeout_s=10.0)
            assert final["outcome"] == "rolled_back"
            assert final["reason"] == "timeout"
            assert standin.state.active_wifi_uuid == old_id
        finally:
            assert (await helper2.stop()).returncode == 0

    async def test_normal_trial_retries_transient_gateway_and_default_read_errors(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """An unreadable Gateway or Default property is retried rather than treated as missing.

        The fault is armed together with the end of the activation, after ``connect`` has
        answered: how often an implementation reads the property before that does not matter.
        """
        work_dir, daemon, standin = nm_env
        net_gw = standin.seed_wifi_profile(ssid="retry-gateway", password="example-password")
        net_def = standin.seed_wifi_profile(ssid="retry-default", password="example-password")

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            # Ethernet up: Wi-Fi is not Default, so its Gateway decides.
            # Ethernet down and no gateway: Default decides.
            for net_id, ethernet_up, gateway, interface, prop in (
                (net_gw, True, "192.0.2.1", NM_IP4_CONFIG_IFACE, "Gateway"),
                (net_def, False, "", NM_ACTIVE_CONN_IFACE, "Default"),
            ):
                standin.state.ethernet_up = ethernet_up
                standin.state.next_activation = ActivationPlan(hang=True)
                started = await helper.call_op("connect", {"network_id": net_id})
                assert started["ok"] is True

                standin.fail_next_property_read(
                    interface,
                    prop,
                    error_name="org.freedesktop.DBus.Error.LimitsExceeded",
                )
                standin.complete_activation(net_id, gateway=gateway)

                # No request until the trial has met the fault: ``status`` reads the property too.
                deadline = asyncio.get_running_loop().time() + 10.0
                while any(standin.state.fail_next_property_reads.values()):
                    if asyncio.get_running_loop().time() >= deadline:
                        raise AssertionError(f"The trial never read {prop}")
                    await asyncio.sleep(0.02)

                final = await _poll_trial_finished(helper, timeout_s=15.0)
                assert final["outcome"] == "connected"
                assert final["reason"] is None
        finally:
            assert (await helper.stop()).returncode == 0

    @pytest.mark.parametrize(
        "edit", [{"priority": 7}, {"hidden": True}], ids=["priority", "hidden"]
    )
    async def test_failed_trial_returns_to_a_network_edited_while_in_use(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
        edit: dict[str, Any],
    ) -> None:
        """NetworkManager does not bring back a profile edited since its activation."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = False
        old_id = standin.seed_wifi_profile(
            ssid="stable-net", password="stable-password-1", active=True
        )
        target_id = standin.seed_wifi_profile(ssid="other-net", password="other-password-1")

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            edited = await helper.call_op("update_network", {"network_id": old_id, **edit})
            assert edited["ok"] is True
            standin.state.next_activation = ActivationPlan(
                succeed=False, delay_s=0.2, fail_reason=NM_DEVICE_STATE_REASON_NO_SECRETS
            )
            started = await helper.call_op("connect", {"network_id": target_id})
            assert started["ok"] is True
            standin.state.next_activation = ActivationPlan()

            final = await _poll_trial_finished(helper, timeout_s=15.0)
            assert (final["outcome"], final["reason"]) == ("rolled_back", "wrong_password")
            # The outcome is reported once the station is back, not before.
            st = await helper.call_op("status")
            assert st["ok"] is True
            assert st["result"]["wifi"]["link"]["network_id"] == old_id

            # H1: emit far more than zbus's 64-message signal queue after way-back activation
            # and verify the helper remains responsive on subsequent requests.
            for _ in range(200):
                standin.emit_wifi_state_changed(
                    NM_DEVICE_STATE_ACTIVATED, NM_DEVICE_STATE_ACTIVATED, 0
                )
            await asyncio.sleep(0.05)
            for _ in range(3):
                st_after = await helper.call_op("status", timeout_s=15.0)
                assert st_after["ok"] is True, (
                    f"Helper went deaf after 200 post-way-back StateChanged signals: {st_after!r}"
                )
                assert st_after["result"]["wifi"]["link"]["network_id"] == old_id
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_failed_trial_ends_when_the_old_network_is_gone(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """The way back is tried a few times, then the trial ends and writes go through."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = False
        old_id = standin.seed_wifi_profile(
            ssid="stable-net", password="stable-password-1", active=True
        )
        target_id = standin.seed_wifi_profile(ssid="other-net", password="other-password-1")

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            edited = await helper.call_op("update_network", {"network_id": old_id, "priority": 7})
            assert edited["ok"] is True
            standin.state.next_activation = ActivationPlan(
                succeed=False, delay_s=0.05, fail_reason=NM_DEVICE_STATE_REASON_SSID_NOT_FOUND
            )
            started = await helper.call_op("connect", {"network_id": target_id})
            assert started["ok"] is True

            final = await _poll_trial_finished(helper, timeout_s=30.0)
            assert (final["outcome"], final["reason"]) == ("rolled_back", "not_in_reach")
            calls = [m for _, m in standin.state.method_log if m == "ActivateConnection"]
            assert 2 <= len(calls) <= 4  # the trial, then one to three ways back
            written = await helper.call_op("add_network", {"ssid": "next-net"})
            assert written["ok"] is True
        finally:
            assert (await helper.stop()).returncode == 0

    async def test_kill_during_activate_connection_preserves_trial_lock_on_restart(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """Finding 5: killing helper mid-ActivateConnection must already have last_trial.json."""
        work_dir, daemon, standin = nm_env
        standin.seed_wifi_profile(ssid="stable-net", password="stable-password-1", active=True)
        target_id = standin.seed_wifi_profile(
            ssid="slow-activate-net", password="candidate-password-1"
        )
        standin.state.activate_call_delay_s = 0.4
        standin.state.next_activation = ActivationPlan(hang=True)

        helper1 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "30"},
        )
        await helper1.start()

        # Start connect in background; kill helper1 as soon as ActivateConnection arrives
        connect_task = asyncio.create_task(
            helper1.call_op("connect", {"network_id": target_id}, timeout_s=10.0)
        )
        deadline = asyncio.get_running_loop().time() + 10.0
        while not any(m == "ActivateConnection" for _, m in standin.state.method_log):
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("ActivateConnection was not called")
            await asyncio.sleep(0.02)

        assert (await helper1.stop(sig=signal.SIGKILL)).returncode == -signal.SIGKILL
        connect_task.cancel()
        with pytest.raises((asyncio.CancelledError, AssertionError, OSError)):
            await connect_task

        assert len(standin.state.checkpoints) == 1
        assert helper1.state_path.is_file(), (
            "last_trial.json must be written before ActivateConnection"
        )

        # Restarted helper sees running trial + live checkpoint and keeps write lock
        helper2 = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            state_dir=helper1.state_dir,
            state_path=helper1.state_path,
            socket_path=helper1.socket_path,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "30"},
        )
        await helper2.start()
        try:
            st = await helper2.call_op("status")
            assert st["ok"] is True
            assert st["result"]["last_trial"]["outcome"] == "running"

            blocked = await helper2.call_op("add_network", {"ssid": "must-not-vanish"})
            assert blocked["ok"] is False
            assert blocked["error"]["code"] == "trial_running"

            standin.trigger_checkpoint_rollback()
            final = await _poll_trial_finished(helper2, timeout_s=10.0)
            assert final["outcome"] == "rolled_back"
            assert final["reason"] == "timeout"
        finally:
            assert (await helper2.stop()).returncode == 0

    async def test_unwritable_state_dir_does_not_lock_helper_in_trial_running(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """A read-only state directory must not abort trial monitoring or wedge writes."""
        work_dir, daemon, standin = nm_env
        old_id = standin.seed_wifi_profile(
            ssid="stable-net", password="stable-password-1", active=True
        )
        target_id = standin.seed_wifi_profile(ssid="target-net", password="target-password-1")
        standin.state.next_activation = ActivationPlan(hang=True)

        ro_state_dir = work_dir / "ro-state"
        ro_state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(ro_state_dir, 0o555)
        try:
            helper = HelperProcess(
                work_dir=work_dir,
                dbus_address=daemon.address,
                state_dir=ro_state_dir,
                extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "1"},
            )
            await helper.start()
            try:
                resp = await helper.call_op("connect", {"network_id": target_id})
                assert resp["ok"] is True
                assert resp["result"]["outcome"] == "running"

                finished = await _poll_trial_finished(helper, timeout_s=6.0)
                assert finished["outcome"] == "rolled_back"
                assert finished["reason"] == "timeout"
                assert standin.state.active_wifi_uuid == old_id

                # Helper is not permanently locked in trial_running
                added = await helper.call_op("add_network", {"ssid": "after-ro-trial"})
                assert added["ok"] is True
            finally:
                result = await helper.stop()
                assert result.returncode == 0
                assert "network_helper.state_save_failed" in result.stdout
        finally:
            os.chmod(ro_state_dir, 0o755)

    async def test_unauthorized_peers_rejected_by_uid_and_gid(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        work_dir, daemon, _standin = nm_env
        current_user = pwd.getpwuid(os.getuid()).pw_name

        # Allowed UID matches, but primary GID does not -> rejected
        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={
                "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS": current_user,
                "SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS": str(os.getgid() + 99999),
            },
        )
        await helper.start()
        client = NetworkHelper(helper.socket_path, timeout_s=2.0)
        try:
            raw_reply = await helper.send_raw(
                json.dumps({"v": 1, "id": str(uuid.uuid4()), "op": "status", "args": {}}).encode(
                    "utf-8"
                )
                + b"\n"
            )
            assert raw_reply == b""

            # Station API client maps SO_PEERCRED rejection cleanly to 503 network_unavailable
            with pytest.raises(ApiError) as caught:
                await client.status()
            assert (caught.value.status, caught.value.code) == (503, "network_unavailable")
        finally:
            result = await helper.stop()
            assert result.returncode == 0
            events = [
                json.loads(line).get("event") for line in result.stdout.splitlines() if line.strip()
            ]
            assert "network_helper.peer_rejected" in events

    async def test_two_clients_at_once_reads_concurrent_and_writes_serialized(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        work_dir, daemon, standin = nm_env
        net_a = standin.seed_wifi_profile(ssid="net-a", password="example-password")
        net_b = standin.seed_wifi_profile(ssid="net-b", password="example-password")
        standin.state.activate_call_delay_s = 0.2
        standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.1)

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            # Two concurrent read clients both succeed
            r1, r2 = await asyncio.gather(
                helper.call_op("status"),
                helper.call_op("list_networks"),
            )
            assert r1["ok"] is True
            assert r2["ok"] is True

            # Two concurrent connect clients: exactly one starts a trial, the other gets
            # trial_running, and only ONE checkpoint is created on NetworkManager.
            c1, c2 = await asyncio.gather(
                helper.call_op("connect", {"network_id": net_a}),
                helper.call_op("connect", {"network_id": net_b}),
            )
            oks = [resp for resp in (c1, c2) if resp["ok"]]
            errs = [resp for resp in (c1, c2) if not resp["ok"]]
            assert len(oks) == 1, f"Expected 1 winner, got c1={c1}, c2={c2}"
            assert len(errs) == 1, f"Expected 1 trial_running refusal, got c1={c1}, c2={c2}"
            assert oks[0]["result"]["outcome"] == "running"
            assert errs[0]["error"]["code"] == "trial_running"
            assert len(standin.state.checkpoints_created) == 1

            await _poll_trial_finished(helper)
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    async def test_password_change_and_connect_at_once_start_one_trial(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """The write lock covers a password change on the active profile, not only ``connect``."""
        work_dir, daemon, standin = nm_env
        active = standin.seed_wifi_profile(ssid="net-a", password="example-password", active=True)
        other = standin.seed_wifi_profile(ssid="net-b", password="example-password")
        standin.state.activate_call_delay_s = 0.2
        standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.1)

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            answers = await asyncio.gather(
                helper.call_op(
                    "update_network", {"network_id": active, "password": "changed-password"}
                ),
                helper.call_op("connect", {"network_id": other}),
            )
            refused = [resp for resp in answers if not resp["ok"]]
            assert len(refused) == 1, f"Expected one trial and one refusal, got {answers}"
            assert refused[0]["error"]["code"] == "trial_running"
            assert len(standin.state.checkpoints_created) == 1

            await _poll_trial_finished(helper)
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    async def test_networkmanager_absent_at_start_gone_in_between_and_back_again(
        self,
        private_bus: tuple[Path, PrivateDBusDaemon],
    ) -> None:
        work_dir, daemon = private_bus
        standin = NetworkManagerStandin(daemon.address)
        standin.seed_wifi_profile(ssid="resilient-net", password="example-password")

        # 1. Start helper BEFORE NetworkManager appears on the private bus
        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            r0 = await helper.call_op("status")
            assert r0["ok"] is False
            assert r0["error"]["code"] == "networkmanager_unavailable"

            # 2. NetworkManager comes up -> same helper process succeeds
            await standin.start()
            r1 = await helper.call_op("list_networks")
            assert r1["ok"] is True
            assert [item["ssid"] for item in r1["result"]["items"]] == ["resilient-net"]

            # 3. NetworkManager disappears in between -> networkmanager_unavailable
            await standin.stop()
            r2 = await helper.call_op("status")
            assert r2["ok"] is False
            assert r2["error"]["code"] == "networkmanager_unavailable"

            # 4. NetworkManager comes back again -> same helper process recovers
            await standin.start()
            r3 = await helper.call_op("status")
            assert r3["ok"] is True
            assert r3["result"]["wifi"]["enabled"] is True
        finally:
            await standin.stop()
            result = await helper.stop()
            assert result.returncode == 0

    async def test_no_password_in_stdout_stderr_answers_files_or_cmdline(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        work_dir, daemon, standin = nm_env
        canary = "canary-household-secret-42"
        canary2 = "canary-replacement-secret-88"
        canary_bad = "bad-pw!"  # too short, invalid
        standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.05)

        # Place trap shims for nmcli/iw ahead of PATH to prove the helper never shells out
        # with passwords on a subprocess command line (ADR-0048 §2.2).
        shim_dir = work_dir / "shim-bin"
        shim_dir.mkdir()
        shim_log = work_dir / "shim-invocations.log"
        for tool in ("nmcli", "iw"):
            shim = shim_dir / tool
            shim.write_text(
                f"#!/usr/bin/env bash\nprintf '%s\\n' \"$0 $*\" >> {shim_log}\nexit 99\n",
                encoding="utf-8",
            )
            os.chmod(shim, 0o755)

        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"PATH": f"{shim_dir}:{os.environ.get('PATH', '')}"},
        )
        await helper.start()
        try:
            # Add protected network
            r_add = await helper.call_op(
                "add_network",
                {"ssid": "secret-check-net", "password": canary, "priority": 5},
            )
            assert r_add["ok"] is True
            assert canary not in json.dumps(r_add)
            pid = r_add["result"]["id"]

            # Connect so last_trial.json is written
            r_conn = await helper.call_op("connect", {"network_id": pid})
            assert r_conn["ok"] is True
            assert canary not in json.dumps(r_conn)
            await _poll_trial_finished(helper)

            # Update password on active network (triggers replacement trial)
            r_upd = await helper.call_op(
                "update_network",
                {"network_id": pid, "password": canary2},
            )
            assert r_upd["ok"] is True
            assert canary2 not in json.dumps(r_upd)
            await _poll_trial_finished(helper)

            # Validation error with password
            r_err = await helper.call_op(
                "add_network",
                {"ssid": "", "password": canary_bad, "priority": 5000},
            )
            assert r_err["ok"] is False
            assert canary_bad not in json.dumps(r_err)

            # Inspect argument list and /proc/<pid>/cmdline (must be readable in CI),
            # plus verify no subprocess shim (nmcli/iw) was ever invoked.
            argv_text = " ".join(helper.argv)
            cmdline_raw = helper.cmdline_bytes()
            if cmdline_raw is None and is_ci():
                pytest.fail("Cannot read /proc/<pid>/cmdline in CI (CI=true)")
            cmdline = cmdline_raw.decode("utf-8", errors="replace") if cmdline_raw else ""
            assert not shim_log.exists(), (
                f"Helper spawned external network CLI: {shim_log.read_text(encoding='utf-8')!r}"
            )
            for secret in (canary, canary2, canary_bad):
                assert secret not in argv_text
                assert secret not in cmdline

            # Inspect every file in state_dir
            for state_file in helper.state_dir.rglob("*"):
                if state_file.is_file():
                    text = state_file.read_text(encoding="utf-8", errors="replace")
                    for secret in (canary, canary2, canary_bad):
                        assert secret not in text
        finally:
            result = await helper.stop()
            assert result.returncode == 0
            for secret in (canary, canary2, canary_bad):
                assert secret not in result.stdout
                assert secret not in result.stderr

    async def test_active_setup_ap_reports_access_point_open_without_wifi_link(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        work_dir, daemon, standin = nm_env
        standin.seed_non_wifi_profile(
            profile_uuid="setup-ap-uuid",
            connection_type="802-11-wireless",
            mode="ap",
            ssid="Silvasonic-0001",
        )
        standin.state.active_ap_uuid = "setup-ap-uuid"

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            st = await helper.call_op("status")
            assert st["ok"] is True
            assert st["result"]["uplink"] is None
            assert st["result"]["wifi"]["enabled"] is True
            assert st["result"]["wifi"]["access_point_open"] is True
            assert st["result"]["wifi"]["link"] is None
            assert st["result"]["last_trial"] is None
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    async def test_bus_restart_during_trial_does_not_spin_and_recovers_trial(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """M1: cutting and restarting the D-Bus daemon mid-trial must not spin."""
        work_dir, daemon, standin = nm_env
        pid = standin.seed_wifi_profile(ssid="example-bus-cut", password="secret-password-1")
        standin.state.next_activation = ActivationPlan(hang=True)

        # Omit ,guid=... so the client can reconnect cleanly after the daemon restarts.
        path_address = f"unix:path={daemon.socket_path}"
        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=path_address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "60"},
        )
        await helper.start()
        try:
            conn = await helper.call_op("connect", {"network_id": pid})
            assert conn["ok"] is True
            assert conn["result"]["outcome"] == "running"

            # Wait briefly so the trial watcher is actively waiting on StateChanged,
            # then cut the D-Bus daemon and bring it back on the same socket path.
            await asyncio.sleep(0.2)
            await standin.stop()
            daemon.stop()
            daemon.socket_path.unlink(missing_ok=True)
            daemon.start()
            standin.bus_address = daemon.address
            standin.state.wifi_state_reads = 0
            await standin.start()

            # Let the trial watcher poll across the recovered bus for ~1.5 s.
            # At 0.5 s poll cadence, healthy watchers do ~3-6 reads; a spin does thousands.
            await asyncio.sleep(1.5)
            reads_after_reconnect = standin.state.wifi_state_reads
            assert reads_after_reconnect <= 20, (
                f"Trial watcher spun after D-Bus reconnect: {reads_after_reconnect} State reads "
                "in 1.5 s (expected ~3 at 0.5 s poll interval)"
            )

            # Once activation finishes on the restarted bus, the trial must complete cleanly.
            standin.complete_activation(pid)
            finished = await _poll_trial_finished(helper, timeout_s=6.0)
            assert finished["outcome"] == "connected"
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    async def test_wrong_dbus_property_type_reports_internal_and_never_commits_trial(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """M3: wrongly typed ActiveConnection.State returns internal and never commits a trial."""
        work_dir, daemon, standin = nm_env
        old_id = standin.seed_wifi_profile(
            ssid="example-wrong-type",
            password="old-password-1",
            active=True,
            ipv4="192.0.2.20",
        )
        standin.set_wrong_active_wifi_state_type(True)

        helper = HelperProcess(
            work_dir=work_dir,
            dbus_address=daemon.address,
            extra_env={"SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": "1"},
        )
        await helper.start()
        try:
            # 1. status must reject the wrongly typed State with error.code == "internal".
            st = await helper.call_op("status")
            assert st["ok"] is False, f"Expected internal error on wrong D-Bus State type: {st!r}"
            assert st["error"]["code"] == "internal"

            # 2. During a trial, wrongly typed ActiveConnection.State must NEVER commit or
            #    delete the old profile, even if Device.State is ACTIVATED with IPv4.
            standin.set_wrong_active_wifi_state_type(False)
            standin.state.next_activation = ActivationPlan(hang=True)
            upd = await helper.call_op(
                "update_network",
                {"network_id": old_id, "password": "new-password-2"},
            )
            assert upd["ok"] is True
            new_id = upd["result"]["trial"]["network_id"]
            standin.set_wrong_active_wifi_state_type(True)
            standin.complete_activation(new_id)
            # Poll last_trial.json on disk while ActiveConnection.State is broken (status itself
            # returns internal while the property is wrong-typed).
            deadline = asyncio.get_running_loop().time() + 10.0
            finished: dict[str, Any] | None = None
            while asyncio.get_running_loop().time() < deadline:
                if helper.state_path.is_file():
                    data = json.loads(helper.state_path.read_text(encoding="utf-8"))
                    if data.get("outcome") != "running":
                        finished = data
                        break
                await asyncio.sleep(0.05)
            assert finished is not None, "Trial did not finish within 6s"
            assert finished["outcome"] == "rolled_back"
            assert finished["reason"] == "timeout"
            assert standin.find_profile_by_uuid(old_id) is not None
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    async def test_limits_exceeded_on_status_emits_unexpected_error_json_log(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """M6: unexpected D-Bus errors during a request emit network_helper.unexpected_error."""
        work_dir, daemon, standin = nm_env
        standin.seed_wifi_profile(
            ssid="example-limits",
            password="secret-password-1",
            active=True,
            ipv4="192.0.2.30",
        )
        standin.fail_next_property_read(
            NM_ACTIVE_CONN_IFACE,
            "Type",
            error_name="org.freedesktop.DBus.Error.LimitsExceeded",
        )

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        req_id = str(uuid.uuid4())
        try:
            st = await helper.call_op("status", req_id=req_id)
            assert st["ok"] is False
            assert st["error"]["code"] == "internal"
        finally:
            result = await helper.stop()
            assert result.returncode == 0

        entries = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        matched = [
            e
            for e in entries
            if e.get("service") == "network-helper"
            and e.get("level") == "error"
            and e.get("event") == "network_helper.unexpected_error"
            and e.get("op") == "status"
            and e.get("request_id") == req_id
            and isinstance(e.get("error"), str)
            and e.get("error")
            and " " not in e.get("error", "")
        ]
        assert matched, f"Expected network_helper.unexpected_error JSON line, got: {entries!r}"

    async def test_expected_backend_internal_error_does_not_emit_unexpected_error_log(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """L1: expected BackendInternalError (e.g. refused scan) must not log unexpected_error."""
        work_dir, daemon, standin = nm_env
        standin.state.fail_scan = True

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            reply = await helper.call_op("scan")
            assert reply["ok"] is False
            assert reply["error"]["code"] == "internal"
        finally:
            result = await helper.stop()
            assert result.returncode == 0

        entries = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        unexpected = [e for e in entries if e.get("event") == "network_helper.unexpected_error"]
        assert not unexpected, (
            f"Expected no network_helper.unexpected_error for refused scan, got: {unexpected!r}"
        )
        assert any(
            e.get("event") == "network_helper.request"
            and e.get("op") == "scan"
            and e.get("outcome") == "internal"
            for e in entries
        ), f"Expected network_helper.request outcome=internal log, got: {entries!r}"

    async def test_scan_preserves_discovery_order_for_equal_signal_strength(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """L2: equal-strength APs stay in GetAllAccessPoints discovery order across scans."""
        work_dir, daemon, standin = nm_env
        expected = [f"equal-ap-{i:02d}" for i in range(1, 9)]
        for ssid in expected:
            standin.seed_access_point(ssid=ssid.encode("utf-8"), strength=70)

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        await helper.start()
        try:
            for _ in range(3):
                reply = await helper.call_op("scan")
                assert reply["ok"] is True
                got = [item["ssid"] for item in reply["result"]["items"]]
                assert got == expected, (
                    f"Equal-strength scan order drifted: {got!r} != {expected!r}"
                )
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    async def test_restart_recovery_does_not_hang_after_many_wifi_signals(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """H1: startup return_after_restart must not leave an unpolled StateChanged stream."""
        work_dir, daemon, standin = nm_env
        standin.state.ethernet_up = False
        old_id = standin.seed_wifi_profile(
            ssid="stable-restart-net",
            password="stable-password-1",
            active=False,
        )
        new_id = standin.seed_wifi_profile(
            ssid="candidate-restart-net",
            password="candidate-password-1",
            active=False,
        )

        helper = HelperProcess(work_dir=work_dir, dbus_address=daemon.address)
        helper.state_dir.mkdir(parents=True, exist_ok=True)
        helper.state_path.write_text(
            json.dumps(
                {
                    "network_id": new_id,
                    "ssid": "candidate-restart-net",
                    "outcome": "running",
                    "reason": None,
                    "started_at": "2026-12-27T08:00:00Z",
                    "finished_at": None,
                    "replaces_network_id": old_id,
                }
            ),
            encoding="utf-8",
        )
        standin.state.next_activation = ActivationPlan(succeed=True, delay_s=0.05)

        await helper.start()
        try:
            final = await _poll_trial_finished(helper, timeout_s=15.0)
            assert final["outcome"] == "rolled_back"
            st = await helper.call_op("status", timeout_s=15.0)
            assert st["ok"] is True
            assert st["result"]["wifi"]["link"]["network_id"] == old_id

            for _ in range(200):
                standin.emit_wifi_state_changed(
                    NM_DEVICE_STATE_ACTIVATED, NM_DEVICE_STATE_ACTIVATED, 0
                )
            await asyncio.sleep(0.05)
            for _ in range(3):
                st_after = await helper.call_op("status", timeout_s=15.0)
                assert st_after["ok"] is True, (
                    "Helper went deaf after 200 post-restart-recovery StateChanged signals: "
                    f"{st_after!r}"
                )
                assert st_after["result"]["wifi"]["link"]["network_id"] == old_id
        finally:
            result = await helper.stop()
            assert result.returncode == 0

    async def test_bus_restart_while_idle_does_not_fail_next_status(
        self,
        nm_env: tuple[Path, PrivateDBusDaemon, NetworkManagerStandin],
    ) -> None:
        """L4: restarting the bus while idle must not fail the very first subsequent status."""
        work_dir, daemon, standin = nm_env
        path_address = f"unix:path={daemon.socket_path}"
        helper = HelperProcess(work_dir=work_dir, dbus_address=path_address)
        await helper.start()
        try:
            st1 = await helper.call_op("status")
            assert st1["ok"] is True

            await standin.stop()
            daemon.stop()
            daemon.socket_path.unlink(missing_ok=True)
            daemon.start()
            standin.bus_address = daemon.address
            await standin.start()
            await asyncio.sleep(0.05)

            for attempt in range(3):
                st = await helper.call_op("status")
                assert st["ok"] is True, (
                    f"status call #{attempt + 1} after idle bus restart failed: {st!r}"
                )
        finally:
            result = await helper.stop()
            assert result.returncode == 0
