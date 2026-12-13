# Weather

> **Status:** planned

**TO-BE:** The `weather` module will be a short-lived periodic fetch job (`services/weather`) that retrieves station weather measurements for the station's coordinate and writes them through core's single environmental writer. It does not own the data model, local sensor ingestion, or the Station API read routes, all of which are shared across every environmental source.

*   [ADR-0053: Environmental Data — One Model for Sensors, Weather Stations and Weather Models](../adr/0053-environmental-data-model-and-sources.md)
*   [Milestone v1.2.0 — Weather](../development/milestones/milestone_1_2_0.md)
