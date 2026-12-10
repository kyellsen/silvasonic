# ADR-0053: Environmental Data — One Model for Sensors, Weather Stations and Weather Models

> **Status:** Proposed • **Date:** 2026-12-10 • **Would amend:** [ADR-0033](0033-unified-naming-and-global-identifiers.md) (the names of the weather table), [ADR-0032](0032-api-first-station-contract.md) (the reserved weather shapes), [ADR-0034](0034-authentication-and-authorization.md) (a role for sensors) • **Plan:** [Milestone v1.2.0](../development/milestones/milestone_1_2_0.md)

## 1. Context & Problem

The roadmap plans weather as v1.2.0. Of it the tree holds one table that nothing writes, two reserved API operations and a planned service that polls Open-Meteo. On 2026-12-10 Kyell asked how to build it: for Germany and the EU first, extensible to other countries without a rebuild, and with an interface for local data from an own weather station or from sensors at the station. He named the data structure and the API as what decides. This ADR agrees: a fetcher can be replaced in a day, while the stored shape goes into a year of data, into exports and into the fleet.

**What a station needs the data for:**

*   to explain activity: bats fly by temperature, wind and rain; a silent night means something else in a storm;
*   to mark recordings that rain and wind made noisy;
*   to show the conditions at the station now;
*   to hand a year of detections to an analysis together with the conditions they were made in.

**What exists (AS-IS, 2026-12-10):**

*   **The table `weather_observations`** is in the baseline migration: one row per time and source, one column per quantity with the unit in its name, a JSON column `extra` and a flag `forecast`. No service writes it. It is empty on every station.
*   **Two reserved operations** of the Station API, `GET /weather/current` and `GET /weather/observations`, marked `planned`, with the same wide shape.
*   **A planned service** ([Weather](../services/weather.md) as it stood until this ADR): a long-running container that polls Open-Meteo every 15 minutes and reports through Redis.

**What the wide table cannot hold:**

*   **The meaning of a value.** A 10-minute mean, a 10-minute sum, a maximum gust and a momentary reading are four different things. The table has no place for the interval or for how a value was aggregated.
*   **Where it was measured.** No height above ground (the DWD measures air temperature at 2 m and at 0.05 m), no distance of the source from the station.
*   **How good it is.** No quality mark, although a weather service publishes a value first unchecked and later checked.
*   **Where it came from.** No record of which fetch, with which library and options, wrote a value.
*   **A new quantity.** Light, particulate matter or gas resistance need a migration each, or go untyped into `extra`.
*   **One unit.** `wind_speed_kmh` stores kilometres per hour; the DWD, the earlier stand and Arbosphere use metres per second.

**What the three earlier attempts show:**

*   **The 2025 stand** (`silvasonic_archiv`, never released) ran a weather container: Open-Meteo's `current` values every 20 minutes into a wide table. Those are model values stored like measurements, with no source record, and a station that was offline has a gap for good.
*   **The stand after it** (`silvasonic_old`) planned a BME280 on I²C beside Open-Meteo and built neither.
*   **Arbosphere**, the sister product, built weather in November 2026 (its FT-41). It first wrote its own client for the DWD's files and replaced it within a day by the library wetterdienst, because the library stitches the DWD's periods, shifts their time zones, tests both and brings the services of other countries. It stores what the library returned as one raw file with a record of the fetch. An own weather station is there a device like any other, with no table or route of its own. Its language rule puts weather in Python.

**Facts about the sources, read on 2026-12-10** (primary sources; what could not be confirmed is listed in §4):

| Source | Coverage | Measured or modelled | Finest resolution | Freshness | History | Key | Data licence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| [DWD open data](https://opendata.dwd.de/climate_environment/CDC/) | Germany | measured at stations | 10 minutes | the `now` part is documented as updated hourly, not finally checked | 10-minute values since 1989 | none | CC BY 4.0 |
| [wetterdienst](https://github.com/earthobservations/wetterdienst) (library, MIT) | 22 services, among them DWD, GeoSphere Austria, MeteoSwiss, Météo-France, KNMI, SMHI, FMI, IMGW, NOAA | as the service | as the service | as the service | as the service | some services | as the service |
| [Bright Sky](https://brightsky.dev/) | measurements almost only for Germany | DWD stations and forecast | hourly | from reports of the last 1.5 hours | since 2010 | none | the DWD's terms |
| [Open-Meteo](https://open-meteo.com/en/terms) | worldwide | modelled | 15 minutes, native in Central Europe and North America only | with each model run | reanalysis since 1940, hourly | none in the free tier | CC BY 4.0; the free tier is for non-commercial use |
| [MeteoGate E-SOH](https://observations.meteogate.eu/) | Europe | measured at stations | as observed | near real time | the last 24 hours only | none for open data | CC BY 4.0 |
| [MET Norway Locationforecast](https://api.met.no/doc/TermsOfService) | worldwide | modelled | — | six-hourly outside the Nordic countries | none | none, an identifying User-Agent | CC BY 4.0 |

*   **Measurements of a weather service can be fetched again at any time.** A station that was offline, or that gets weather a year after it started recording, loses nothing. A value of a sensor at the station exists once.
*   **wetterdienst has no slim install.** Polars and PyArrow are hard dependencies. Its version went from 0.183.0 (2026-11-03) to 0.205.0 (2026-12-09).
*   **Its cost, measured** on the development laptop (x86-64, Python 3.15, wetterdienst 0.183.0 in Arbosphere's environment, no network): `import wetterdienst.provider.dwd.observation` takes 1.0 s and peaks at 174 MB of resident memory; Polars alone 0.4 s and 48 MB. On disk the Polars runtime takes 170 MB and PyArrow 166 MB. Of these Silvasonic's lock holds Polars today, for the development tool `db-viewer` only. Nothing is measured on a Raspberry Pi yet.
*   **No Rust crate does what wetterdienst does.** crates.io holds small clients for single services and none for station lists, periods and units across services.

## 2. Decision

**TO-BE.** **We chose:** one long-form data model for every environmental value whatever its origin, one write contract that every origin passes through, the DWD's station measurements through wetterdienst as the first source, fetched by a short-lived job, and one HTTP operation as the way in for local data.

**Reasoning:** the model and the contract are what a year of data, the exports and the fleet depend on, so they are decided for every origin at once. Everything behind them, which service, which library, which language, stays replaceable.

### 2.1 Three kinds of source

| Kind | Example | Can it be fetched again? | Rule |
| --- | --- | --- | --- |
| `sensor` | a sensor on the station's I²C bus; an own weather station beside it | no | values are only ever added; they belong to what a station archives |
| `provider_station` | DWD station 06163 | yes | a later fetch replaces a value, because the service checks it after publishing it |
| `model_grid` | Open-Meteo's grid cell at the station's coordinate | yes | never shown or exported as a measurement |

A source records who provides it, the provider's own id, a name, its position and elevation, its distance from the station when it was chosen, and the attribution its licence asks for.

### 2.2 The tables

Four tables replace `weather_observations`. The migration states them exactly; this is their shape.

| Table | One row is | Holds |
| --- | --- | --- |
| `environment_sources` | an origin (§2.1) | kind, provider, the provider's id, name, position, `elevation_m`, `distance_m`, attribution, a JSON profile for what only one kind has (a sensor's driver and bus address) |
| `environment_series` | one quantity as one source delivers it | source, quantity, unit, aggregation (`instant`, `mean`, `sum`, `min`, `max`), `interval_s`, `height_m` |
| `environment_observations` | one value | series, `observed_at`, value, quality, the fetch that wrote it |
| `environment_fetches` | one fetch from a provider | source, window, time, adapter and library with their versions, the options that shaped a value, row count, outcome |

*   **Time.** `observed_at` is UTC in the database's integer microseconds. For an aggregated value it is the end of its interval, as the DWD and wetterdienst give it; the series carries the interval. A detection at time *t* therefore belongs to the one value whose interval contains *t*, and the join never touches a time zone. The prior-art survey found time-zone errors in exactly this join in BirdNET-Go ([survey](../development/research/prior_art_2026_11.md), BirdNET-Go, "Integrations and operations").
*   **Quantities come from one catalogue** in `silvasonic.core.schemas`: key, storage unit, the CF standard name where one exists (`air_temperature`, `relative_humidity`, `wind_speed`, `wind_from_direction`, `wind_speed_of_gust`), and the labels in every language of the interface. Keys and storage units are Arbosphere's wherever it has the quantity: `air_temperature` in °C, `relative_humidity` as a fraction (shown in %), `air_pressure_station` in hPa, `wind_speed` and `wind_gust_maximum` in m/s, `wind_direction` in degrees, `precipitation_amount` in mm, durations in seconds. A value of Silvasonic then reads in Arbosphere and in the Atlas without a mapping.
*   **A quantity outside the catalogue is refused.** A new one is an entry in the catalogue and needs no migration. Nothing goes into a JSON overflow.
*   **The unit rule of ADR-0033** says a quantity carries its unit in its name. A long table cannot do that for `value`; its unit is a column of the series. Every other column keeps the rule (`interval_s`, `height_m`, `distance_m`, `elevation_m`).
*   **A value the source does not have is not stored.** `environment_fetches` says which window was read, so a missing row inside a fetched window means the source had none.
*   **Quality** is one of three states: not checked by the source, checked, marked suspect. The source's own flags stay with the provider, which can be read again.
*   **No forecast.** The flag `forecast` goes. A forecast has two times, when it was issued and what it is for, and would be a table of its own if a use ever asks for one.
*   **Size, estimated, not measured:** five 10-minute datasets give about 2,600 rows a day and under a million a year for a station; a sensor read once a minute for three quantities gives about 1.6 million a year.

### 2.3 One write contract

*   `ObservationBatch` in `silvasonic.core.schemas` describes a source, its series and their values, and for a provider the record of the fetch.
*   One module of core writes the four tables and is their only writer in the gate's list (`TABLE_WRITERS`). It converts nothing: a batch carries the catalogue's storage units or is refused.
*   A batch of a `sensor` adds values and ignores the ones it already has, so a repeated delivery does no harm. A batch of a provider or a model replaces the values of its window.
*   Each batch is written in short transactions. The database has one writer at a time ([ADR-0037](0037-sqlite-station-database.md)), and the Indexer must never wait for weather.

### 2.4 The Station API

The contract owns the operations and their fields ([`docs/api/openapi.yaml`](../api/openapi.yaml)); this ADR decides what they are for.

*   **`/environment` replaces the reserved `/weather` operations.** [ADR-0032](0032-api-first-station-contract.md) lets `/api/v1` only grow. Its reason is that a client may rely on what a station serves. No station has served these two operations, and the web interface holds generated types for them and calls neither. The reserved shape repeats the table this ADR replaces, so it changes before its first implementation instead of being carried.
*   **Reading:** the newest value of each quantity with its source and its age, preferring a sensor to a weather station to a model; values over time for charts, by quantity and source, in the series' own interval or in coarser steps the server computes; the sources with distance and attribution.
*   **Writing: one operation takes a batch of observations.** It is the way in for every local value. The station's own sensor reader is its first client; an own weather station that pushes in a vendor's format gets a translator in front of the same operation. The operation converts the units it knows into the catalogue's and refuses the rest.
*   **A role `sensor`** may call this one operation and nothing else. [ADR-0034](0034-authentication-and-authorization.md) names its three roles a start that can grow; a sensor console or a microcontroller holding an `operator` token could change settings.
*   **Detections get no weather columns.** The API joins by time when it reads (§2.2).

### 2.5 Sources and adapters

An adapter turns one provider into batches: it names the sources near a coordinate and fetches a window from one of them.

*   **First adapter: the DWD's 10-minute station measurements through wetterdienst**, the datasets `wind`, `wind_extreme`, `temperature_air` and `precipitation` that Arbosphere fetches, and `solar` (sunshine duration and radiation, which mark dawn and cloud).
*   **The station is chosen per dataset**: the nearest one whose record covers the window and holds that dataset. Arbosphere takes every dataset from the wind station, because its question is wind. It counted on 2026-11-13 that of the 278 wind stations whose files reach the end of 2023, 210 also hold air temperature; here temperature decides as much as wind. The model carries several sources and each one's distance, so this costs nothing.
*   **The library is pinned exactly**, and a test holds the installed version to what stored values were written with: parameter names, units, options. The request names every option that shapes a value, so no default of the library does; every plausibility check of the library marks a value and never removes it. Both are Arbosphere's rules.
*   **Tests never call a provider.** They replay a recorded answer through the same seam the live source uses.
*   **Cadence:** each hour the values since the last stored one; each day the last days again, which replaces unchecked values by checked ones; after a time offline everything since the last stored value. One command fetches any window, for instance a year that was recorded before weather existed.
*   **The library's file cache stays off the storage medium.** A station may run from an SD card ([ADR-0049](0049-reference-hardware-media-and-platforms.md)).
*   **Further countries** are further services of the same library: a table that maps the service's parameters to the catalogue, the pin test and one live comparison each.
*   **Where no weather service is in reach:** an adapter for Open-Meteo, of kind `model_grid`, off unless the operator chooses it. Its free tier is for non-commercial use, which fits Silvasonic's licence but not every operator; it takes a key for the others.
*   **Attribution** is stored with the source, shown wherever its values are shown and written into every export. CC BY 4.0 asks for it.

### 2.6 Language and runtime

*   **The adapters and the job are Python.** [ADR-0045](0045-rust-signal-kernels.md) admits a block to Rust by four conditions. None holds: fetching is no loop over samples, no budget has been measured and missed, the result is not needed in a browser, and no fragile dependency would go. A Rust version would also mean writing wetterdienst's work again for every country.
*   **A job, not a service.** A timer starts it; it fetches, writes and exits. A long-running Python process would hold 170 MB and more for seconds of work an hour, on a station whose budget is counted in megabytes ([ADR-0020](0020-resource-limits-qos.md)). The job gets a memory limit and the out-of-memory order of an analysis worker, from a measurement on the reference station, in the one place the limits live. It writes a status file like every service ([ADR-0041](0041-service-status-and-logs-without-redis.md)).
*   **It runs as a native unit.** v0.13.0 moves the station's services from containers to systemd units. No container image is built for weather. Until a station runs native units, nothing fetches on it, and nothing is lost by that (§1).
*   **The sensor reader is undecided between Python and Rust.** It is the one long-running part: a reading a minute from an I²C bus. It talks to nothing but the write operation of §2.4, so its language is free, and maintained crates exist for the bus and the common sensors. It is decided by ADR-0045's rule when it is built, with the memory of a Python process measured.
*   **Recording comes first** ([AGENTS.md](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md) §1). The job never runs in the Recorder, holds no lock longer than one short write, and a provider that does not answer costs one run.

### 2.7 Where the code lives

*   The adapters and the job are one workspace member, `services/weather` (`silvasonic.weather`). The name is reserved in the workspace's exclude list.
*   The catalogue, `ObservationBatch`, the models and the writer are in core.
*   The adapters import core's schemas and nothing else of the station. When the fleet server wants to fetch for a station's coordinate, they move into a package of their own, as the shared HTTP pieces did.

### 2.8 What leaves a station

*   **Sensor values** cannot be fetched again. They are part of what the station archives and reports; [ADR-0038](0038-connection-classes-and-upload-path.md) gets their data tier when the upload path is built.
*   **Provider and model values** never go over a metered link. A server that knows the station's coordinate and its sources fetches them itself.
*   **The export** (v1.4.0) carries sources, series and observations as tables, with the attribution.

## 3. Options Considered

*   **Keep the wide table and widen it with `extra`:** Rejected. §1 lists what it cannot hold; each gap would be closed by a convention inside JSON that no schema checks.
*   **Store what the library returned as a raw file and ingest it, as Arbosphere does:** Rejected for the station. Arbosphere has one intake for every device's files and uses it here too. A station has one database and no intake; the record of the fetch keeps the provenance, and the provider keeps the raw truth.
*   **Open-Meteo as the one source** (the 2025 stand and the planned service): Rejected. Its values are modelled, not measured; the free tier excludes commercial operators, and users report refused calls below its limits ([survey §4.7](../development/research/prior_art_2026_11.md)). It stays as the source of last resort.
*   **Bright Sky:** Rejected. Hourly, measurements almost only for Germany, maintained by one person in spare time, and nothing wetterdienst does not give.
*   **MeteoGate E-SOH as the European source:** Not now. It serves the last 24 hours only, so a station that was offline for two days has a gap for good. Worth another look as the source of current values across Europe.
*   **An own client for the DWD's files, in Python or Rust:** Rejected. Arbosphere wrote one and dropped it the next day. Every further country would be written again.
*   **Everything in Rust:** Rejected by ADR-0045's own rule (§2.6).
*   **wetterdienst's REST server beside the station's services:** Rejected. One more long-running process, and the station would still need the model and the contract.
*   **A long-running weather service** (the planned service): Rejected. It holds memory all day for seconds of work.
*   **Fetching on the fleet server only:** Rejected. A station works alone; the MVP says so. The same adapters can run on a server later (§2.7).
*   **A sensor driver that writes the database:** Rejected. It would be a second way into the tables and would give a process that talks to hardware the database. Through the write operation an own sensor and a neighbour's weather station are one case.
*   **The OGC SensorThings API as the station's API:** Rejected as too large for a station. The model maps onto it (a station is a Thing, a series a Datastream), so a projection can follow, as Arbosphere has one.

## 4. Consequences

*   **Positive:**
    *   One shape for a sensor, a weather service and a model; a new quantity or a new country changes no table.
    *   Every value says what it means, where it was measured, how good it is and which fetch wrote it.
    *   Weather can be added to a year of recordings afterwards, so it does not compete with the work for 2027-01-01.
    *   The same keys and units as Arbosphere.
    *   A station's own sensors and a foreign weather station use one way in.
*   **Negative:**
    *   PyArrow and the Polars runtime enter a station's environment, about 340 MB on disk, and wheels for the station's Python on aarch64 become a condition of every install.
    *   wetterdienst is released several times a week. The pin and its test make an upgrade a piece of work each time.
    *   The DWD's newest values are up to an hour old and more. Only a sensor at the station shows the present.
    *   A reader of the long table gets no row with every quantity side by side; the API builds that view.
    *   A reserved shape of the API changes, and the generated types of the web interface with it.
    *   A fourth role.

### What can be merged when

The code can be built before v1.2.0 and merged switched off, as the roadmap's release rule allows for work of a later milestone. Three parts are not isolated, and each has a condition:

| Part | Reaches | Condition |
| --- | --- | --- |
| The migration | every station, at its next rollout | it takes the next free number when it merges; the old table is empty, so it is as cheap now as it will ever be |
| The contract | the Station API and the generated types of the web interface | merged with the regenerated types, or the web gate fails |
| The dependencies | `uv.lock` and every environment built from it | wheels of PyArrow and Polars for the station's Python on aarch64, checked before the lock changes |

Everything else, the adapters, the job, the catalogue, the writer and the read operations, reaches nothing that runs. The [milestone](../development/milestones/milestone_1_2_0.md) orders the parts.

### What was measured and read for this ADR

*   **Measured** (2026-12-10, development laptop): the import cost and the size on disk named in §1, with `/usr/bin/time` on `python -I -c "import …"` in Arbosphere's environment.
*   **Read at the source** (2026-12-10): the table of §1; wetterdienst's releases, dependencies and provider list; the DWD's terms of use (May 2024) and the description of its 10-minute data; the terms of Open-Meteo and of MET Norway; the MeteoGate observations API and its time extent of 24 hours.
*   **Read in the sister repository:** Arbosphere's FT-41, its language ADR and its catalogue of quantities.
*   **Not confirmed:** the finest resolution of each service inside wetterdienst (its coverage page could not be read); the licences of KNMI, Météo-France and the UK Met Office; the text of the annex of Regulation (EU) 2023/138 on high-value datasets.
*   **Not done:** no call to a weather service, here or in Arbosphere, whose first live fetch still waits; no measurement on a Raspberry Pi; no measurement of the database's growth.

### Open: Kyell decides

| Question | Recommended | Alternatives |
| --- | --- | --- |
| This ADR | accept | — |
| The model's name | `environment_*` for the tables and `/environment` in the API, because light and particulate matter are no weather; the module the user switches stays `weather` | `weather_*` everywhere |
| When it is built | the model, the contract and the write operation now, switched off; the rest as v1.2.0 | everything at v1.2.0; or all of it before 2027-01-01, if a sensor shall record from the first day |
| The first live fetch from the DWD | yes, for the two stations' coordinates, as the first task of the milestone | — |
| One weather station for every dataset, or one per dataset | per dataset (§2.5) | Arbosphere's rule: the wind station serves all |
| Datasets | Arbosphere's four and `solar` | the four |
| The source where no weather service is in reach | Open-Meteo, marked as a model, off unless chosen | none; MET Norway's forecast, which has no history |
| Who may post observations | a role `sensor` for that one operation | an `operator` token |
| The first sensor at a station | one for temperature and humidity (SHT4x), or with pressure (BME280) | none before v1.2.0 |

### These documents change when the ADR is accepted and built

*   `docs/glossary.md`: Weather Observation becomes the terms of §2.1 and §2.2.
*   [ADR-0033](0033-unified-naming-and-global-identifiers.md): its row for the weather table, and the unit rule's exception for a long table.
*   [ADR-0032](0032-api-first-station-contract.md) and `docs/api/openapi.yaml`: the reserved operations.
*   [ADR-0034](0034-authentication-and-authorization.md): the role `sensor`.
*   [ADR-0020](0020-resource-limits-qos.md)'s limits and their budget test: the job.
*   `AGENTS.md` §5: wetterdienst among the libraries.
*   `VISION.md` and `docs/arch/frontend_features.md`: where they describe weather.
*   `ROADMAP.md`: the plan's link, and the version if the order changes. Both are the chief session's.
