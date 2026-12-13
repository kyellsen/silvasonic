# Milestone v1.2.0 — Weather

> **Target:** v1.2.0 — Environmental data: the measurements of weather services and of sensors at the station, beside the detections
>
> **Status:** 🧩 Begun ([ADR-0053](../../adr/0053-environmental-data-model-and-sources.md) accepted on 2026-12-13 with its recommended answers; Phase 2 data contract and Phase 4 read operations built and switched off; Phase 1 measurements, Phase 3, Phase 4 UI/detection join and Phases 5–6 pending)
>
> **References:** [ADR-0053](../../adr/0053-environmental-data-model-and-sources.md), [ADR-0020](../../adr/0020-resource-limits-qos.md), [ADR-0032](../../adr/0032-api-first-station-contract.md), [ADR-0034](../../adr/0034-authentication-and-authorization.md), [ADR-0039](../../adr/0039-schema-migrations.md), [ADR-0041](../../adr/0041-service-status-and-logs-without-redis.md), [ADR-0045](../../adr/0045-rust-signal-kernels.md), [Weather service spec](../../services/weather.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** n/a (none written yet; [Web-Interface](../../user_stories/web_interface.md) and [Dashboard](../../user_stories/dashboard.md) name weather as a module)

---

## Overview (TO-BE)

The decisions are ADR-0053's; this plan orders the work. Its six phases fall into parts that depend on little:

*   **Phases 1 to 3 need nothing of a later milestone.** The measurements, the data contract and the fetch job can be built now and merged switched off.
*   **Phase 4 needs the web interface** (v0.11.0) for its second half.
*   **Phase 5 needs the API's tokens** ([ADR-0034](../../adr/0034-authentication-and-authorization.md), v0.10.0).
*   **Running the job on a station needs native units** (v0.13.0). No container is built for it.

Weather does not compete with the target of 2027-01-01: a weather service's measurements can be fetched for any past window, so a year of recordings gets its weather whenever this milestone lands. The one exception is a sensor at the station, whose values exist once. If a sensor shall record from the first day, Phases 2 and 5 come before that day.

### What can be merged when

| Part | Phase | Reaches | Merge |
| --- | --- | --- | --- |
| Catalogue, `ObservationBatch`, models, writer | 2 | core only; nothing calls them | any time |
| The migration | 2 | every station at its next rollout | any time, alone in its number; the old table is empty |
| The contract and the read operations | 2, 4 | the Station API and the generated types of the web interface | together with the regenerated types |
| wetterdienst in `uv.lock` | 3 | every environment built from the lock | after the wheel check of Phase 1 |
| Adapters and job | 3 | nothing that runs: the module is seeded off and no unit starts the job | any time after the lock |
| The write operation | 5 | the Station API | with the API's tokens |
| The job on a station | 3 | the station's memory budget | with native units, after the measurement of Phase 1 |

---

## Phase 1: Decisions and Measurements

**Goal:** The open questions of ADR-0053 are answered and the cost on the reference station is known before anything is built on an estimate.

### Tasks

- [x] Kyell decides the questions of [ADR-0053](../../adr/0053-environmental-data-model-and-sources.md) §4 and the ADR is accepted *(decided and accepted on 2026-12-13; `docs/glossary.md`, ADR-0033, ADR-0032, `docs/api/openapi.yaml` and `ROADMAP.md` updated in Phase 2)*
- [ ] Update the remaining documents named in [ADR-0053](../../adr/0053-environmental-data-model-and-sources.md) §4: [ADR-0034](../../adr/0034-authentication-and-authorization.md), [ADR-0020](../../adr/0020-resource-limits-qos.md), `AGENTS.md` §5, `VISION.md` and [Frontend Features](../../arch/frontend_features.md)
- [ ] The first live fetch from the DWD through wetterdienst, for the coordinates of both stations: the five datasets of ADR-0053 §2.5 over three days. Record which weather station serves which dataset and at what distance, how old the newest value is, and keep the answer as the recorded source of the tests
- [ ] On the Raspberry Pi 5 with 4 GB, beside a running Recorder: wheels of PyArrow and Polars for the station's Python on aarch64; the time and peak memory of the import and of one hourly run; what the library writes to disk and how its cache is kept off the storage medium
- [ ] Set the job's memory limit and its place in the out-of-memory order from that measurement ([ADR-0020](../../adr/0020-resource-limits-qos.md))
- [ ] Measure how the database grows with a year of 10-minute values for one station (a generated year is enough)
- [ ] Decide the version of wetterdienst to pin, and whether it is Arbosphere's

---

## Phase 2: Data Contract

**Goal:** Every environmental value has one shape and one way into the database, before any source exists.

### Tasks

- [x] The quantity catalogue in `silvasonic.core.schemas`: key, storage unit, CF standard name, labels; keys and units as Arbosphere's catalogue has them
- [x] `ObservationBatch` and the record of a fetch as schemas of core
- [x] A migration that drops `weather_observations` and creates the four tables of ADR-0053 §2.2; the ORM models; the fixture of the new schema version
- [x] The writer module in core: a sensor's batch adds and ignores what exists, a provider's batch replaces its window, a unit that is not the catalogue's is refused, every batch in short transactions
- [x] The gate: the writer as the only entry of the four tables in `TABLE_WRITERS`; the models against the schema the migrations build
- [x] `docs/api/openapi.yaml`: the `/environment` operations in place of the reserved `/weather` ones, still `planned`; the schemas in core; `pnpm run gen:api` in the same change
- [x] The glossary and [ADR-0033](../../adr/0033-unified-naming-and-global-identifiers.md) name the new terms

---

## Phase 3: DWD Adapter and Fetch Job

**Goal:** A station fetches the measurements of the nearest DWD stations by itself, catches up after a time offline, and can fetch any past window on command.

### Tasks

- [ ] The workspace member `services/weather` (`silvasonic.weather`): the adapter protocol and the DWD adapter on wetterdienst, pinned exactly; the import rule in the gate (the adapters import core's schemas and nothing else of the station)
- [ ] The map from the DWD's parameters to the catalogue, with interval, aggregation and height; a parameter without a mapping stops the run
- [ ] The pin test: parameter names, units and options of the installed library against what stored values were written with
- [ ] A recorded source that replays the answer of Phase 1 through the seam the live source uses; no test calls a provider
- [ ] The choice of the weather station per dataset, with its distance stored at the source
- [ ] The job: the hourly fetch since the last stored value, the daily fetch of the last days again, the catch-up after a gap, and a command for any window
- [ ] The `weather` settings section and the module `weather`, seeded switched off
- [ ] The status file ([ADR-0041](../../adr/0041-service-status-and-logs-without-redis.md)); the limits in the one place they live and in the budget test
- [ ] The timer unit and the job's unit, when the station runs native units (v0.13.0)
- [ ] A soak on a station: a week of hourly runs beside a running Recorder, with no gap in the recordings and no run over its limit

---

## Phase 4: Read Operations and the Everyday View

**Goal:** A person sees the conditions at the station now, and the detections against them.

### Tasks

- [x] The read operations served: the newest value of each quantity with source and age; values over time; the sources *(served by `silvasonic-api` when the `weather` module exists and is enabled in `modules`; returns `404 module_unavailable` while absent or disabled)*
- [ ] The join by time of a detection with the value whose interval contains it, in one module of the API
- [ ] The dashboard shows the current conditions with the source of each value
- [ ] One chart: detections over time against temperature, wind and rain
- [ ] The attribution of every source wherever its values are shown
- [ ] `GET /info` names the capability `weather` when the module is on

---

## Phase 5: Local Data

**Goal:** A value measured at the station reaches the database through one operation, whoever measured it.

### Tasks

- [ ] The write operation and the role `sensor` ([ADR-0034](../../adr/0034-authentication-and-authorization.md)); a repeated batch changes nothing
- [ ] The units the operation converts, and the refusal of a quantity outside the catalogue
- [ ] The reader for the first sensor on the station's I²C bus, posting to that operation; Python or Rust by the rule of [ADR-0045](../../adr/0045-rust-signal-kernels.md), with the memory of the Python process measured
- [ ] How a sensor is mounted so that it measures the air and not the housing, in the hardware guide
- [ ] A translator for one own weather station's upload format, Ecowitt's first

---

## Phase 6: Further Countries and the Export

**Goal:** A station outside Germany gets measurements, and one outside every network gets modelled values that say what they are.

### Tasks

- [ ] A second weather service of wetterdienst, GeoSphere Austria first: its map to the catalogue, the pin test and one live comparison
- [ ] The Open-Meteo adapter of kind `model_grid`, off unless chosen, with the operator's key as a setting
- [ ] The provider follows the station's coordinate where the operator has not chosen one
- [ ] The export of v1.4.0 carries sources, series and observations, with the attribution

---

## Out of Scope (Deferred)

| Item                                                         | Target Version |
| ------------------------------------------------------------ | -------------- |
| Forecasts                                                    | not planned    |
| Sun and moon (twilight, phase, altitude), computed on read   | not planned    |
| Rain and wind recognised from the audio                      | not planned    |
| Sound levels and acoustic indices                            | a worker of its own |
| Light, particulate matter and gas sensors beyond the first   | after v1.2.0   |
| Current values across Europe from MeteoGate                  | after v1.2.0   |
| Fetching on the fleet server for a station's coordinate      | Fleet Stage 2  |

> **Note:** The sensors of [VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md) ("Climate & Air Quality", light, particulate matter) use the write operation of Phase 5; each needs an entry in the catalogue and a driver, and no change to a table.
