# ADR-0058: Central Applications — in Containers, in an Area of Their Own

> **Status:** Accepted • **Date:** 2026-12-25 • decided by the owner
> **Extends:** [ADR-0042](0042-native-units-rust-first.md) §2 (stations run without containers, the fleet server stays one), [ADR-0047](0047-fleet-stage-1-status-reports.md) §2.7 (where the server's code lives)
> **Related:** [ADR-0050](0050-fleet-platform-identity-and-tenancy.md) (still proposed; only its sentence that the platform runs in containers is decided here), [ADR-0032](0032-api-first-station-contract.md), [ADR-0036](0036-svelte-spa-frontend.md)

## 1. Context & Problem

The repository holds two kinds of programs. One kind runs on a **station**: a Raspberry Pi in the field that must record without a network. The other runs **centrally**, once for many stations, on a server: today the fleet server, later the parts of a public platform. They are deployed by different means, at different times, on different hardware, and a fault in one must not stop the other.

The records say this for the fleet server alone, and the code says it only in part (read on 2026-12-25):

*   The fleet server's code lies in `services/` between the station's services.
*   It imports no station service and no station table, and a test holds that. The test reads direct imports only: `silvasonic.fleet.app` still loads the station's settings schema, because `silvasonic.core.schemas` loads every schema it has.
*   The Console's pages take three components out of the station's own folders in `web/`. No rule says what either side may use.
*   No test says that a central application runs in a container, or that a station does not.

## 2. Decision

**We chose:** central applications run in containers and stations run none. Central applications live in `central/`, in this repository. The two sides share interfaces and a few named building blocks, nothing else.

### 2.1 Where things run

*   **Everything central runs in a container.** An application in `central/<name>/` has a `Containerfile` there and its deployment in `deploy/<name>/` as a Quadlet, with a Compose file beside it for other hosts. It has no native systemd unit in this repository.
*   **Nothing on a station runs in a container.** No unit, installer step or image of a station needs a container engine, and the station image installs none. The Compose file of the station services is a development tool until the container lane of the roadmap removes it.
*   **A station release holds no central application.** What `build_venv.py` excludes follows from the content of `central/`, not from a list kept by hand.

### 2.2 Where the code lives

*   `central/<name>/` for central applications, `services/<name>/` for what runs on a station, `packages/` for what is shared. The fleet server moves from `services/fleet` to `central/fleet`. Its Python package keeps its name, `silvasonic.fleet`, and so do its distribution and its image.
*   **One repository.** Station and server change their contract in one commit, and one gate tests both ends. A repository of its own is worth its cost when somebody else maintains one side or when the sides stop sharing a contract.
*   **One release number.** Station and server are tagged together and deployed apart. What runs together is decided by the protocol version of the report (`N` and `N - 1`, [ADR-0042](0042-native-units-rust-first.md) §2.7), never by equal release numbers.

### 2.3 What the sides may share

*   **A central application reaches, directly or through others, only:** `silvasonic.apikit`; the contract schemas (`core.schemas.api`, `core.schemas.fleet`, `core.schemas.alerts` and what these need to describe their fields); and the building blocks `core.ids`, `core.logging`, and the engine, migration and type modules of `core.database`. It reaches no settings schema, no model and no table of a station.
*   **A central application imports no other central application** and no station service. No station service imports a central application.
*   **The list is closed.** The test names every shared module; a new one is an edit of that list with a reason.
*   **In `web/`, the Console and the Station app stay one build** ([ADR-0047](0047-fleet-stage-1-status-reports.md) §2.7), because the Console shows a station's own documents with the station's own cards. Fleet code imports from fleet folders and shared folders; station code never imports from fleet folders. A component both need lies in a shared folder.

### 2.4 A public view over many stations

The public view (working title "Atlas") is **an application of its own** when it is built: `central/<name>/`, its own container, its own web front end.

*   It reads **released, aggregated data** through an interface made for it. It opens neither the fleet server's database nor its admin listener, and holds no station token.
*   Releasing data is an act of the fleet side. What a public visitor can see is decided there, not filtered in the public application.
*   A break-in at the public application therefore yields what was public anyway.

Nothing of it is built with this record. Its interface gets a contract and a record of its own.

## 3. Options Considered

*   **Native units for the central side too, one way for everything:** Rejected. What ruled containers out on a station does not hold on a server: an image store of gigabytes on an SD card, and a second runtime beside the native Recorder. On a server an image is the unit that is pulled, rolled back and moved to another host, and the identity provider and PostgreSQL of a later platform come as images.
*   **A repository of its own for the central side:** Rejected for now (§2.2).
*   **Leaving the code in `services/` and writing the rule down only:** Rejected. A folder is seen by every builder and matched by every glob; a sentence is not.
*   **The public view as a third mode of the web app:** Rejected. It has other visitors, needs search engines to read it, and would put the administration's code and the public page into one build.

## 4. Consequences

*   **Positive:** which side a program belongs to is visible in its path and tested. A change of the station's settings no longer reaches the server's process.
*   **Negative:** one move that touches every glob over `services/*`. Links to the old path in old records break unless they are changed with it.
*   **Not changed:** the image's name, the ports, the variables, the data directory and the deployment of a server that runs.
