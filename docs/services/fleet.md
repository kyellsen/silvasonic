# Fleet Server

> **Status:** partial (fleet stage 1; the roadmap assigns the version) · **Tier:** none: it runs on a server, not on a station · **Ports:** 8000 (public: reports, info, health), 8001 (reading and administration, loopback)

Accepts the status reports of stations, serves them under the [Fleet API contract](../api/index.md#fleet-api) and sends a message when a station falls silent or a microphone stops recording ([ADR-0047](../adr/0047-fleet-stage-1-status-reports.md), *proposed*). The container image, the Console and the example to run it follow in [Milestone: Fleet Stage 1](../development/milestones/milestone_fleet_stage_1.md).
→ Full documentation: [services/fleet/README.md](https://github.com/kyellsen/silvasonic/blob/main/services/fleet/README.md)
