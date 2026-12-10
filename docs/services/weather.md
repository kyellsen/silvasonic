# Weather

> **Status:** planned - Not implemented · **Tier:** 2 · **Instances:** Single (a job a timer starts, no long-running process)

> [!WARNING]
> **Docs-as-Code Trap:**
> This is a temporary **Planning Document**. When the service is implemented, do **NOT** copy this file into the source code as its `README.md`!
> Instead, strictly follow the format in `../../services/_template_readme.md` and the rules in `docs/STRUCTURE.md`. Once implemented, this file must be replaced by an abstract link-stub.

**TO-BE:** A job that fetches the measurements of the nearest weather stations for the station's coordinate and stores them in the station's database, so that acoustic activity can be read against the conditions it happened in.

The decisions behind this page are in [ADR-0053](../adr/0053-environmental-data-model-and-sources.md), which is *Proposed*: the data model, the write contract, the sources, the language and the runtime. The tasks are in [Milestone v1.2.0](../development/milestones/milestone_1_2_0.md). This page says what the service is and where its edges are; it repeats neither.

---

## 1. The Problem / The Gap

*   **Recordings without their conditions.** Whether bats fly depends on temperature, wind and rain. A night without detections means one thing in calm weather and another in a storm, and nothing on the station says which it was.
*   **Rain and wind are noise.** They mask calls and cause false detections. Without the conditions, a detection during a downpour counts like any other.
*   **Aligning by hand.** Today a researcher downloads the data of a weather service and aligns its timestamps with the detections, with every time-zone mistake that invites.

## 2. User Benefit

*   **Detections with their weather:** "the bat passes of this month against the temperature at dusk", "every detection made during rain".
*   **The conditions at the station now** on the dashboard, with the source of each value and its age.
*   **A year that was recorded before weather was switched on** gets its weather afterwards, because a weather service's measurements can be fetched again at any time.
*   **Measured values, with their origin:** the weather station, its distance and the attribution its licence asks for.

## 3. Core Responsibilities

The service owns the fetch from weather services. It does not own the data model, the write path or the API: those are core's and the API service's, and every other origin of environmental values uses them too ([ADR-0053](../adr/0053-environmental-data-model-and-sources.md) §2.3, §2.4).

### Inputs

*   **The station's coordinate** from the `station` settings. Without one the job does nothing and says so in its status.
*   **The module switch `weather`** and the `weather` settings section: which provider, which datasets.
*   **A weather service's open data over HTTPS.** First the DWD's 10-minute station measurements, through the library wetterdienst.
*   **The newest value already stored**, read from the database. It is the only memory the job has.

### Processing

*   **Choose the sources:** for each dataset the nearest weather station whose record covers the window.
*   **Fetch the window:** each hour the values since the last stored one, each day the last days again (the service replaces unchecked values by checked ones), after a time offline everything since the last stored value. One command fetches any window.
*   **Map to the catalogue:** each parameter of the provider becomes a quantity of the catalogue in its storage unit, with its interval, its aggregation and its height. A parameter without a mapping stops the run instead of being stored under a guess.

### Outputs

*   **Batches of observations**, handed to core's writer with the record of the fetch. The job writes no table itself.
*   **A status file**, like every service ([ADR-0041](../adr/0041-service-status-and-logs-without-redis.md)): last run, last value, the sources in use, the last error.

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                                                   |
| ---------------- | -------------------------------------------------------------------------------------------------------------- |
| **Immutable**    | Yes — each run reads the settings at its start ([ADR-0019](../adr/0019-unified-service-infrastructure.md))     |
| **DB Access**    | Yes — reads `settings`, writes observations through core's writer only                                         |
| **Concurrency**  | One run at a time; a run that is still going when the next is due is not started twice                         |
| **State**        | Stateless — what to fetch next follows from the database                                                       |
| **Privileges**   | Rootless, no hardware ([ADR-0007](../adr/0007-rootless-os-compliance.md))                                      |
| **Resources**    | Seconds of work an hour; about 170 MB at its peak while the library is loaded (measured on a laptop, not yet on the reference station) |
| **QoS Priority** | Expendable, in the order of an analysis worker; the limit and the value live with the other limits ([ADR-0020](../adr/0020-resource-limits-qos.md)) |

*   **Recording comes first.** The job never runs in the Recorder, holds no database lock longer than one short write, and a weather service that does not answer costs one run.
*   **No network, no weather.** A station without a connection stores nothing and catches up when it has one.
*   **Nothing is written to the storage medium but the database.** The library's file cache is kept off it; a station may run from an SD card.

## 5. Configuration & Environment

The job needs no infrastructure variable of its own that is known today. It has no port: a job has no health endpoint, its status file says how it is. It reads the database and the workspace as every service with database access does.

Which provider it asks, which datasets it fetches and how often are application settings, not environment variables, and the station's coordinate is the `station` section's. The variable for the library's cache directory is named when the job is built.

## 6. Technology Stack

*   **Weather services:** [wetterdienst](https://github.com/earthobservations/wetterdienst) (MIT), pinned exactly and held by a test; its frames are Polars.
*   **Where no weather service is in reach:** Open-Meteo over `httpx`, as modelled values, off unless chosen.
*   **Database:** `sqlalchemy` (async) and `aiosqlite`, through core.
*   **Language:** Python ([ADR-0053](../adr/0053-environmental-data-model-and-sources.md) §2.6).

## 7. Open Questions & Future Ideas

*   The questions Kyell decides are listed in [ADR-0053](../adr/0053-environmental-data-model-and-sources.md) §4.
*   **A reader for sensors at the station** (temperature, humidity, pressure, later light and particulate matter) is a part of its own. It posts to the Station API's write operation and is no part of this job. Whether it is Python or Rust is decided when it is built.
*   **An own weather station that pushes** in its vendor's format gets a translator in front of the same operation, Ecowitt's upload format first.
*   **Current values across Europe** from EUMETNET's MeteoGate, which serves the last 24 hours of many countries' stations.
*   **Sun and moon** (twilight, moon phase and altitude) are computed from the coordinate and the time. They need no fetch and no table, and are no part of this service.

## 8. Out of Scope

*   **Does NOT** read sensors or take local measurements (the Station API's write operation and the sensor reader).
*   **Does NOT** serve data to a client (the API service).
*   **Does NOT** show anything (the web interface).
*   **Does NOT** store forecasts — measurements, and modelled values of the present where no measurement is in reach.
*   **Does NOT** analyse audio for rain or wind (a worker of its own, if it is built).
*   **Does NOT** upload what it fetched: a server that knows the station's coordinate fetches it itself.

## 9. References

*   [ADR-0053](../adr/0053-environmental-data-model-and-sources.md) — the data model, the sources, language and runtime (proposed)
*   [Milestone v1.2.0](../development/milestones/milestone_1_2_0.md) — phases and tasks
*   [ADR-0020](../adr/0020-resource-limits-qos.md) — limits and the order under memory pressure
*   [ADR-0041](../adr/0041-service-status-and-logs-without-redis.md) — status files
*   [ADR-0045](../adr/0045-rust-signal-kernels.md) — which block is written in which language
*   [Prior-art survey, §4.7](../development/research/prior_art_2026_11.md) — weather sources and sensor drivers as of November 2026
*   [Glossary](../glossary.md) — Weather, Weather Observation, Module
*   [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md) — milestone v1.2.0
