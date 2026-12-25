# ADR-0048: Network Setup of a Station — Wi-Fi

> **Status:** Accepted • **Date:** 2026-12-06 • **Decided by Kyell on 2026-12-06:** the four questions of §4 • **Builds on:** [ADR-0038](0038-connection-classes-and-upload-path.md) (reads the connection type), [ADR-0034](0034-authentication-and-authorization.md) (roles), [ADR-0035](0035-https-and-certificates.md) (HTTPS), [ADR-0042](0042-native-units-rust-first.md) (native systemd host architecture)

## 1. Context & Problem

**AS-IS (2026-12-06).** A station reaches its network over Ethernet only. Raspberry Pi OS Lite, the station's operating system, manages networks with NetworkManager. On a Raspberry Pi 5 it keeps Wi-Fi switched off until a Wi-Fi country is set. The prototype playbook (`deploy/prototype/`) is gaining a bridge: a variable switches the radio on or off and sets the country, and the operator enters the network with an `nmcli` command at the device. Silvasonic itself knows nothing about Wi-Fi. The only plan is an old sketch of a Wi-Fi hotspot tab in the web interface ([frontend features](../arch/frontend_features.md#tab-network), [web interface §4.7](../services/web_interface.md#47-settings-tabs)).

Kyell set the goal on 2026-12-06: Wi-Fi is reproducible and a fixed part of Silvasonic; only the exact Wi-Fi network still has to be given; Wi-Fi operation is the default and can be switched on or off on purpose; network name and password can be entered in the web interface.

Five things bound the design:

*   **Recording never depends on the network** (AGENTS.md §1, Data Capture Integrity). No network change may stop, restart or slow a Recorder.
*   **The network belongs to the host.** NetworkManager runs as root on the host. Every Silvasonic service runs in a rootless container ([ADR-0004](0004-use-podman.md), [ADR-0007](0007-rootless-os-compliance.md)), and Tier 2 containers are immutable ([ADR-0013](0013-tier2-container-management.md)).
*   **A Wi-Fi password is a credential of somebody else's network.** It is often the household's own password, so it must not travel or rest anywhere it does not have to.
*   **A station in the field has nobody next to it.** A wrong password or a removed network must not cut it off for good.
*   **From v0.14.0 a station runs a read-only A/B operating system image** (decided by Kyell on 2026-12-05, to be recorded in ADR-0044). Whatever the network setup writes must live on a partition that survives an update.

## 2. Decision

**TO-BE.** **We chose:** Wi-Fi as part of the product, owned by NetworkManager and changed only through one small host service, the **network helper**. The Station API passes requests to it and holds no network state of its own. Wi-Fi is switched on by default, and a station keeps a list of known networks. The password goes from the request straight into NetworkManager and is never returned, stored by Silvasonic, logged or reported. A new network is tried under a NetworkManager checkpoint, which rolls back by itself when the trial fails.

### 2.1 What a station keeps

| Item | Default | Where it lives | Who may change it |
| --- | --- | --- | --- |
| Wi-Fi on or off | on | NetworkManager's radio switch (`WirelessEnabled`) | `admin` |
| Wi-Fi country | set at installation (§2.6) | the operating system's regulatory setting | `admin` |
| Known networks: name (SSID), password, hidden flag, priority | none | one NetworkManager system profile each | `admin` |
| Ethernet | as the operating system brings it up | NetworkManager | nobody through Silvasonic |

*   **NetworkManager is the only record.** The station database keeps no copy of the radio switch, the country or the networks. There is no `network` settings section. A copy would be a second truth that the Controller would have to reconcile, and the password could not be part of it anyway.
*   **Known networks are NetworkManager's Wi-Fi client profiles**, whoever created them: the helper, the installer, or an `nmcli` command at the device. NetworkManager chooses among visible networks by `connection.autoconnect-priority` (higher first, then the one used most recently). The list in the web interface is that order.
*   **Ethernet is never touched.** It works as it does today; where both links are up, the helper leaves NetworkManager's choice of route as it is.
*   **Personal networks only:** WPA2 and WPA3 Personal (`key-mgmt` `wpa-psk`, which covers both) and open networks. Enterprise networks (802.1X) are out of scope.

### 2.2 The network helper

A system service on the host, root, small, with a fixed list of operations:

*   read the network state;
*   scan for networks;
*   switch the radio;
*   set the country;
*   add, change, remove and reorder Wi-Fi client profiles;
*   try a profile (§2.4).

It talks to NetworkManager over D-Bus, not through `nmcli`. A command line is readable by every local user in `/proc`, so a password on it is a password shown to every process on the host.

*   **It accepts nothing else.** It refuses every operation on a profile that is not a Wi-Fi client profile: Ethernet, VPN, its own setup access point (§2.5). It refuses a change that would leave the station without any uplink, unless the request says so explicitly (§2.4).
*   **One way in.** It listens on a Unix socket owned by root and the station user's group (`/run/silvasonic-network-helper/network-helper.sock`). Originally mounted into the `api` container only; under native systemd units ([ADR-0042](0042-native-units-rust-first.md) §2.10), every other unit (including the Recorder, Controller, Processor, analysis workers, Fleet-Agent, database oneshots, memory-class, and Caddy) hides `/run/silvasonic-network-helper` via `InaccessiblePaths=-/run/silvasonic-network-helper`, while the helper checks the peer's user (`SO_PEERCRED`). The Controller, the workers and the Recorders have no path to it. Because non-root station services share system user `silvasonic`, this mount-namespace isolation guards against mistakes, not against hostile code running under the same user.
*   **It is the one component that talks to NetworkManager.** ADR-0038 has the Cloud-Sync-Worker read the connection type from NetworkManager over the system D-Bus. Once the helper exists, that read goes through the helper too, and no container needs the system bus.
*   **It never touches recording.** It starts, stops and restarts no container. It runs with a memory limit and a high `OOMScoreAdjust`, so it is the first thing the kernel would drop, not a Recorder.
*   **Before v0.13.0** it is one systemd system unit that the prototype playbook installs, as it installs `silvasonic.service` today. **From v0.13.0** it is part of the host component ADR-0042 describes. Its socket interface stays the same.

### 2.3 The password

*   **It goes to NetworkManager and nowhere else.** The request body reaches the helper, and the helper writes the password into the profile as a secret owned by the system (`psk-flags` 0). NetworkManager keeps it in its keyfile, readable by root only; it ignores keyfiles that anybody else can read.
*   **Never in the station database, a log line, an audit entry, an API answer, a backup or a station report.**
    *   The API answers `has_password: true`. NetworkManager's `GetSettings` never includes secrets either.
    *   The audit log ([ADR-0034](0034-authentication-and-authorization.md)) records who added or changed which network, without the password.
    *   The Gateway and the API do not log request bodies of these operations.
*   **Write access is `admin` only.** Reading the known networks is `viewer`. A scan shows the networks around the station, and so where it is, so it is `admin`. Until ADR-0034 is built there are no roles: whoever holds the Gateway's credential may read and write, as for every other operation.
*   **Plain HTTP until HTTPS exists, with a warning.** The write operations do not wait for [ADR-0035](0035-https-and-certificates.md). Until it is built they go over plain HTTP behind the Gateway's credential, and the page warns as long as its connection is not encrypted.
    *   The warning says what can be read: the password, by anyone who can listen on the path between the browser and the station.
    *   It says when that does not matter: when the browser is connected through the very network whose password is typed. Anyone who can listen there knows that password already.
    *   It says when it does matter: the password of another network, typed over a Wi-Fi that others share.
    *   There is no mode and no switch for it. The warning is a hint, shown while the connection is plain HTTP, and it disappears by itself once the station serves HTTPS.
    *   Over the setup access point (§2.5) the link itself is encrypted with the unit's own password.

### 2.4 Not locking a station out

*   **Adding a network does not switch to it.** The new profile is stored and becomes a candidate. A station with one radio cannot join a second network while it stays on the first, so a password can only be proven by switching.
*   **Switching is a trial under a checkpoint.** "Connect now" makes the helper call NetworkManager's `CheckpointCreate` for the Wi-Fi device only, with a rollback timeout (90 s, to be confirmed by measurement) and `DELETE_NEW_CONNECTIONS`. The helper then activates the profile.
    *   If the device reaches the activated state with an address and a default route before the timeout, the helper calls `CheckpointDestroy` and the change stays.
    *   Otherwise NetworkManager rolls back by itself when the timeout expires, even if the helper has died in between.
    *   Ethernet is outside the checkpoint and is not disturbed.
*   **A profile is never edited in place while it carries the uplink.** The documentation does not say whether a rollback restores changed profile settings or only device state. So a new password for the active network becomes a new profile, and it is tried as above. The old profile is deleted only after the trial succeeded.
*   **The answer survives the switch.** A user connected over the old Wi-Fi loses the page while the station tries the new network. The helper keeps the outcome of the last trial (network, outcome, time). `GET /network` serves it once the user is back on either network.
*   **Cutting the uplink needs an explicit request.** Switching Wi-Fi off, or removing the active network, while no Ethernet link is up leaves the station unreachable. The API refuses that with `409` unless the request carries `confirm: true`. Then it is a decision, for example for a station meant to run offline.

### 2.5 No known network in reach: the setup access point (from v0.13.0)

A station in the field with no Ethernet link and no known network in reach opens its own access point after 10 minutes.

*   **SSID** `Silvasonic-<short station id>`, WPA2 with a password unique to the unit, printed on it like the setup code of ADR-0034.
*   **It serves the web interface** at NetworkManager's shared address (`ipv4.method shared`, 10.42.0.1).
*   **It closes when a known network is joined.** Every 15 minutes it also steps aside for a scan, so a network that comes back is found.
*   **`admin` can switch it off.**

It is built with v0.13.0, when the helper becomes part of the host component; until then a station without a network is reached with a cable. This turns the old hotspot sketch into a recovery path, not an operating mode. NetworkManager creates such a profile with `802-11-wireless.mode ap`, and the profile belongs to the helper. While the access point is open, the radio is not a client.

### 2.6 The first network of a fresh station

All paths end in the same NetworkManager profile, so the station behaves the same whichever path set it up.

1.  **Installation sets the country**, and optionally the first network, as Raspberry Pi Imager does today. With v0.14.0 that is the installer of the A/B image; until then it is the prototype playbook and the `nmcli` command at the device.
2.  **Ethernet and the web interface:** plug in a cable, sign in, add the network, try it, unplug.
3.  **The setup access point** (§2.5), where there is neither; from v0.13.0.

*   **The country** is needed before the radio may transmit at all. Installation asks for it. The web interface shows it and proposes the country of the station's time zone when the two differ. The station never changes the country by itself: a wrong country breaks the law of the place, not only the link.
*   **With the A/B image** NetworkManager's profiles and the country setting live on the persistent partition, not in the image. Which directory that is gets decided in ADR-0044.

### 2.7 What the station shows, and what the fleet sees

`GET /network` answers what [ADR-0038](0038-connection-classes-and-upload-path.md) needs and what a person needs on the settings page:

*   **The uplink:** the connection that carries the default route: type (`ethernet` | `wifi`), connected since, IPv4 address, metered flag. While there is none, the uplink is `null`.
*   **The radio:** on or off, the country, whether the setup access point is open.
*   **The Wi-Fi connection:** SSID, the known network it uses, signal in percent, band, link rate, connected since. It is shown whether or not it carries the uplink: with Ethernet plugged in, the signal can be read before the cable is pulled. Its details stand here only, not in the uplink.
*   **The last trial** (§2.4).

The known networks, with name, priority, hidden flag and `has_password`, are a list of their own (`GET /network/wifi/networks`, §2.8), not part of this state.

ADR-0038 decides what the connection type means for uploads (its classes). This ADR decides how the connection comes about and what the station shows about it.

The fleet ([ADR-0047](0047-fleet-stage-1-status-reports.md)) gets type, signal, link rate and connected-since as optional fields of the station report. A weak signal is the most likely reason a station goes quiet. The fleet does not get the SSID or addresses. A network name can be looked up in public Wi-Fi maps and locate a station more precisely than the coarsened location of ADR-0047 §2.5.

### 2.8 Operations for the contract ([ADR-0032](0032-api-first-station-contract.md))

They are in `docs/api/openapi.yaml` under the tag `Network`, added with v0.10.0.

| Operation | Role | Purpose |
| --- | --- | --- |
| `GET /network` | `viewer` | State of §2.7 |
| `PATCH /network/wifi` | `admin` | `enabled`, `country`; `confirm` when it cuts the uplink |
| `GET /network/wifi/scan` | `admin` | Visible networks: SSID, signal, security, known or not |
| `GET /network/wifi/networks` | `viewer` | Known networks in priority order |
| `POST /network/wifi/networks` | `admin` | Add: SSID, password, hidden, priority; stores, does not switch |
| `PATCH /network/wifi/networks/{id}` | `admin` | Password, priority, hidden |
| `DELETE /network/wifi/networks/{id}` | `admin` | Remove; `confirm` when it cuts the uplink |
| `POST /network/wifi/networks/{id}/connect` | `admin` | Trial under a checkpoint (§2.4); `202`, the outcome in `GET /network` |

`confirm` is a query parameter (`?confirm=true`), not a field of the body. Without the helper (a development machine, a station before its installation) the operations answer `503 network_unavailable`.

## 3. Options Considered

*   **A polkit rule that lets the station user change NetworkManager, used from the `api` container over the system D-Bus:** Rejected.
    *   NetworkManager's actions are coarse. `org.freedesktop.NetworkManager.settings.modify.system` covers every system profile, Ethernet included; `network-control` covers starting and stopping every connection.
    *   A rule can grant the action, not limit it to Wi-Fi profiles. The station user, and every process that reaches the bus as that user, could then delete the Ethernet profile.
    *   The `api` container is the one service other machines talk to; it should hold the least.
*   **The Controller with rights over NetworkManager:** Rejected. The Controller already holds the Podman socket, the widest right on the station. Network rights on top would make one process able to stop the recording and cut the station off. The Controller reconciles containers (ADR-0013, ADR-0017), and the network is not one.
*   **A `network` settings section in the station database, reconciled onto the host:** Rejected. It is a second truth beside NetworkManager, and the password cannot be part of it. The rule of ADR-0017, desired state in the database, fits what Silvasonic owns. The network is the host's.
*   **The password encrypted in the station database:** Rejected. The key would sit on the same disk, and the database is copied into backups and diagnostics.
*   **`nmcli` at the device as the product's way (the prototype bridge):** Kept as the way until the helper exists, not as the product. It needs SSH and a shell, and with the password on the command line it lands in the shell history. Where it stays, it uses `nmcli --ask`, as the Raspberry Pi documentation does.
*   **A ready-made captive-portal tool for the first setup:** Rejected. Such tools bring their own web page and access point logic outside the Station API, its roles, its audit log and its translations.
*   **systemd-networkd or wpa_supplicant directly:** Rejected. The operating system ships NetworkManager, ADR-0038 reads from it, and its checkpoints are what makes §2.4 safe.
*   **Wi-Fi off by default, switched on per station:** Rejected. Kyell wants Wi-Fi as the default way to operate a station.
*   **The setup access point as a permanent mode** (as the old sketch had it): Rejected. An access point open all the time exposes the station to anybody in reach, and it keeps the radio from joining a network.
*   **Wi-Fi passwords through the web interface only over HTTPS** (the draft's recommendation): Rejected by Kyell on 2026-12-06. It would hold the settings page back until ADR-0034 and ADR-0035 are built, although the common case, the password of the network the browser is using, exposes nothing an eavesdropper there does not know. The warning of §2.3 covers the other case.
*   **A mode or a switch for "own stations" that allows plain HTTP:** Rejected. Silvasonic has one professional behaviour for everybody; ease comes from defaults and hints, never from modes.
*   **No setup access point; a station without a network is visited with a cable:** Rejected by Kyell on 2026-12-06. A station in the field would need a visit for a changed household password.
*   **The country derived from the time zone alone, or fixed to `DE`:** Rejected. A time zone can span several countries, and a station can be set up before its time zone is; a fixed country is wrong for the first station abroad.
*   **The SSID in the fleet report:** Rejected. It can locate a station through public Wi-Fi maps (§2.7), and the fleet needs the link's quality, not its name.

## 4. Consequences

*   **Positive:**
    *   Wi-Fi is set up the same way on every station: at installation, in the web interface or at the setup access point. It is described by the contract and testable against it.
    *   The household password exists in one place on the station, NetworkManager's root-only keyfile.
    *   A wrong password costs the station a short trial, not its connection.
    *   One component talks to NetworkManager, and no container needs the system bus.
*   **Negative:**
    *   One more host service, in Python or as a small binary, with root rights. Its interface must stay narrow, and its tests need a NetworkManager. A NetworkManager in a container, or the station itself, serves for that; a mock does not prove the checkpoint.
    *   A password change of the active Wi-Fi briefly drops a user connected over it.
    *   A station restored onto new hardware has no Wi-Fi password, because no backup carries one. The operator enters it again, or uses Ethernet or the setup access point.
    *   The country setting is outside NetworkManager. Its mechanism on Raspberry Pi OS (raspi-config writes it; the documentation does not say where) is read off the station before the helper is built.
    *   The setup access point puts a radio service on a station in the field. Its password must be unique per unit, and it must close by itself.
    *   Until ADR-0035 is built, a password typed over another shared network is readable on the way. The page says so; it cannot prevent it.
*   **Open:**
    *   Where NetworkManager's profiles and the country live on the A/B image (ADR-0044).
    *   The trial's rollback timeout and the access point's waiting times, after measurement on the station.

### Decided by Kyell on 2026-12-06

| # | Question | Decision |
| --- | --- | --- |
| 1 | A Wi-Fi password through the web interface before HTTPS (ADR-0035) and sign-in (ADR-0034) exist | Yes, over plain HTTP behind the Gateway's credential, with the warning of §2.3 on the page |
| 2 | Setup access point when neither Ethernet nor a known network is in reach | Yes, built with v0.13.0 (§2.5) |
| 3 | Where the Wi-Fi country comes from | Asked at installation; the web interface proposes the country of the station's time zone when the two differ |
| 4 | What the fleet sees of the network | Type, signal, link rate, connected since; no network name, no addresses |

### These documents change

*   [Frontend features](../arch/frontend_features.md#tab-network) and [web interface §4.7](../services/web_interface.md#47-settings-tabs): the Network tab becomes the known networks, the radio and the country, and the hotspot entry becomes the setup access point.
*   [ADR-0038](0038-connection-classes-and-upload-path.md): the connection type is read through the helper.
*   [ADR-0047](0047-fleet-stage-1-status-reports.md) and `docs/api/fleet-openapi.yaml`: the network fields of the station report.
*   `docs/api/openapi.yaml`: the operations of §2.8.
*   `docs/glossary.md`: network helper, known network, setup access point.
*   `deploy/prototype/README.md`: the `nmcli` bridge points to the helper.
*   ADR-0042 and ADR-0044, when they are written: the helper as part of the host component, and the persistent place of the network setup.
