{% include "../README.md" %}

# Documentation Index

## Project Overview

- [Vision](VISION.md)
- [Milestone Roadmap](ROADMAP.md)
- [Agents](AGENTS.md)
- [Documentation Structure](STRUCTURE.md)

## Architecture

- Architecture Overview
- [Filesystem Governance](arch/filesystem_governance.md)
- [Messaging Patterns & Protocols](arch/messaging_patterns.md)
- [Port Allocation](arch/port_allocation.md)
- [Microphone Profiles](arch/microphone_profiles.md)
- [Lite Station (Pi Zero 2 W)](arch/lite_station.md) *(planned)*
- [Lifecycle Configuration](arch/lifecycle-configuration.md)
- [Frontend Feature Specs](arch/frontend_features.md) · [Frontend Design System](arch/frontend_design_system.md) · [Web Interface Shell](arch/web_interface_shell.md)
- [Station API contract](api/index.md) *(draft)* · [Fleet API contract](api/index.md#fleet-api) *(proposed)*
- [Cross-Language Data Contracts](arch/contracts/index.md): [Recorder Config](arch/contracts/recorder_config.md) · [Service Status](arch/contracts/service_status.md) · [Segment Journal](arch/contracts/segment_journal.md) · [Release Manifest](arch/contracts/release_manifest.md) · [Fleet Report](arch/contracts/fleet_report.md) · [Slot Bundle](arch/contracts/slot_bundle.md) · [Update Channel](arch/contracts/update_channel.md)

## Services

### Implemented
- [Controller](services/controller.md) · [Database](services/database.md) · [Recorder](services/recorder.md)
- [Processor](services/processor.md) · [BirdNET](services/birdnet.md) · [Bats](services/bats.md) *(partial)*
- [Redis](services/redis.md)
- [Gateway](services/gateway.md) · [API](services/api.md) *(partial)*

### Planned
- [Web-Interface](services/web_interface.md) · [Icecast](services/icecast.md)
- [Weather](services/weather.md) · [Tailscale](services/tailscale.md)
- [Fleet-Agent](services/fleet_agent.md)

## Central Applications (`central/`)

- [Fleet Server](services/fleet.md) *(partial)*

## Deployment

- [Deployment Guide](deployment/README.md)
- [Station A/B Conversion Runbook (Steps 0 to 5)](deployment/ab-conversion-runbook.md) *(partial)*
- [Provisioning New Stations](deployment/provisioning.md) *(partial)*
- [Update Server & Offline Root CA Runbook](deployment/update_server.md) *(partial)*
- [Fleet Server Deployment](deployment/fleet_server.md) *(TO-BE)*

## ADRs

- [ADR-0001: Use uv as Python Package and Project Manager](adr/0001-use-uv.md)
- [ADR-0002: Use pyproject.toml for Configuration and Dependencies](adr/0002-use-pyproject-toml.md)
- [ADR-0003: Frontend Architecture ("The Modern Monolith")](adr/0003-frontend-architecture.md) *(retired — obsolete, superseded by ADR-0036)*
- [ADR-0004: Use Podman instead of Docker](adr/0004-use-podman.md) *(superseded by ADR-0042 for stations)*
- [ADR-0005: Separation of Immutable Code & Mutable State ("Two-Worlds")](adr/0005-two-worlds-separation.md)
- [ADR-0006: Host Bind Mounts as Default Persistence Strategy](adr/0006-bind-mounts-over-volumes.md) *(retired — obsolete, superseded by ADR-0042 for stations)*
- [ADR-0007: Rootless Podman & OS Compliance](adr/0007-rootless-os-compliance.md) *(amended by ADR-0042)*
- [ADR-0008: Domain-Driven Workspace Isolation](adr/0008-domain-driven-isolation.md)
- [ADR-0009: Zero-Trust Data Sharing Policy](adr/0009-zero-trust-data-sharing.md)
- [ADR-0010: Naming Conventions](adr/0010-naming-conventions.md)
- [ADR-0011: Audio Recording Strategy (Raw vs Processed)](adr/0011-audio-recording-strategy.md) *(amended by ADR-0042 / ADR-0051)*
- [ADR-0012: Use Pydantic for Data Validation](adr/0012-use-pydantic.md)
- [ADR-0013: Tier 2 Container Management — Podman-Only with podman-py](adr/0013-tier2-container-management.md) *(superseded by ADR-0042 for stations)*
- [ADR-0014: Dual Deployment Strategy — Compose (Dev) / Quadlets (Prod)](adr/0014-dual-deployment-strategy.md) *(retired — obsolete, superseded by ADR-0042 for stations)*
- [ADR-0015: NVMe-Only Storage Policy](adr/0015-nvme-only-storage.md) *(retired — obsolete, superseded by ADR-0049)*
- [ADR-0016: Hybrid YAML/DB Profile Management](adr/0016-hybrid-yaml-db-profiles.md)
- [ADR-0017: Service State Management — Desired vs. Actual State](adr/0017-service-state-management.md)
- [ADR-0018: Worker Pull Orchestration — Self-Service Analysis via DB Polling](adr/0018-worker-pull-orchestration.md)
- [ADR-0019: Unified Service Infrastructure — SilvaService Pattern](adr/0019-unified-service-infrastructure.md) *(superseded by ADR-0042 for stations)*
- [ADR-0020: Resource Limits & QoS — Protecting Data Capture Integrity](adr/0020-resource-limits-qos.md) *(amended by ADR-0042)*
- [ADR-0021: Frontend Design System — Tailwind CSS + DaisyUI + ECharts + Wavesurfer.js](adr/0021-frontend-design-system.md)
- [ADR-0022: Live Log Streaming — Podman Logs via Redis SSE](adr/0022-live-log-streaming.md) *(amended by ADR-0042)*
- [ADR-0023: Configuration Management — YAML Seed, DB Settings, Users Table](adr/0023-configuration-management.md)
- [ADR-0024: FFmpeg Audio Engine — Externalizing the Real-Time Audio Path](adr/0024-ffmpeg-audio-engine.md) *(superseded by ADR-0051 and ADR-0042)*
- [ADR-0025: Recordings Table — Standard PostgreSQL Table (No Hypertable)](adr/0025-recordings-standard-table.md) *(retired — obsolete, superseded by ADR-0037)*
- [ADR-0026: Database Engine Selection for Edge Analytics](adr/0026-timescaledb-edge-analytics.md) *(retired — obsolete, superseded by ADR-0037)*
- [ADR-0027: BirdNET Inference Engine](adr/0027-birdnet-inference-engine.md)
- [ADR-0028: Logging Cadence & Stats Extensibility](adr/0028-logging-cadence-and-stats.md) *(renumbered from duplicate ADR-0030)*
- [ADR-0029: System Worker Orchestration](adr/0029-system-worker-orchestration.md) *(superseded by ADR-0042 for stations)*
- [ADR-0030: Database Runtime Resilience (Soft-Fail Loops)](adr/0030-database-resilience.md)
- [ADR-0031: Runtime Tuning via DB Snapshot Refresh](adr/0031-runtime-tuning-snapshot-refresh.md)
- [ADR-0032: API-First Station Contract](adr/0032-api-first-station-contract.md)
- [ADR-0033: Unified Naming and Global Identifiers](adr/0033-unified-naming-and-global-identifiers.md)
- [ADR-0034: Authentication and Authorization](adr/0034-authentication-and-authorization.md)
- [ADR-0035: HTTPS and Certificates](adr/0035-https-and-certificates.md) *(proposed)*
- [ADR-0036: Svelte Single-Page Application on the Station API](adr/0036-svelte-spa-frontend.md)
- [ADR-0037: SQLite as the Station Database](adr/0037-sqlite-station-database.md)
- [ADR-0038: Connection Classes and the Upload Path](adr/0038-connection-classes-and-upload-path.md) *(proposed)*
- [ADR-0039: Schema Migrations as Numbered SQL Files](adr/0039-schema-migrations.md)
- [ADR-0040: Storage — What a Station Keeps, Archives and Runs On](adr/0040-storage-classes.md)
- [ADR-0041: Service Status and Logs without Redis](adr/0041-service-status-and-logs-without-redis.md) *(carried forward by ADR-0042)*
- [ADR-0042: Native systemd Units and Rust-First Station Architecture](adr/0042-native-units-rust-first.md) *(accepted)*
- [ADR-0043: Python 3.14, until ai-edge-litert ships for 3.15](adr/0043-python-3-14.md)
- [ADR-0044: Rollout, Read-Only A/B OS Images and Pull Updates](adr/0044-rollout-and-updates.md) *(amended by ADR-0042, 2026-12-22 & 2026-12-29)*
- [ADR-0045: One Language per Building Block — Rust Kernels Where the Station Computes](adr/0045-rust-signal-kernels.md) *(amended by ADR-0042)*
- [ADR-0046: Analysis Models — Permissive by Default](adr/0046-permissive-analysis-models.md)
- [ADR-0047: Fleet Stage 1 — Stations Report Their Status](adr/0047-fleet-stage-1-status-reports.md) *(accepted)*
- [ADR-0048: Network Setup of a Station — Wi-Fi](adr/0048-network-setup-wifi.md)
- [ADR-0049: Reference Hardware, Storage Media and Platforms](adr/0049-reference-hardware-media-and-platforms.md)
- [ADR-0050: Fleet Platform Identity, Tenancy and Remote Access (Stage 2)](adr/0050-fleet-platform-identity-and-tenancy.md) *(proposed)*
- [ADR-0051: Native Rust Recorder Binary and FLAC-First Local Storage](adr/0051-rust-recorder-and-flac-first-storage.md) *(accepted)*
- [ADR-0053: Environmental Data — One Model for Sensors, Weather Stations and Weather Models](adr/0053-environmental-data-model-and-sources.md) *(proposed)*
- [ADR-0055: Agent-Native Access — MCP for the Station and the Fleet Server](adr/0055-agent-native-access-mcp.md) *(accepted: direction)*
- [ADR-0056: The State Layout of a Station for A/B Updates](adr/0056-station-state-layout-for-ab-updates.md) *(accepted)*
- [ADR-0057: Provisioning New Stations — from a Blank Medium to a Station in the Fleet](adr/0057-provisioning-new-stations.md)
- [ADR-0058: Central Applications — in Containers, in an Area of Their Own](adr/0058-central-applications.md) *(accepted; extends ADR-0042)*
- [ADR-0059: Station Services Move to Rust, One at a Time](adr/0059-station-services-to-rust.md) *(accepted; amends ADR-0042)*
- [ADR-0060: Several Models on One Recording — Every Call Counted Once](adr/0060-several-models-on-one-recording.md) *(proposed)*

## Development

- [Commit Message Guidelines](development/commit.md) — Standardized commit message format
- [Milestone v0.1.0](development/milestones/milestone_0_1_0.md) — Concrete implementation plan for Base Setup
- [Milestone v0.2.0](development/milestones/milestone_0_2_0.md) — Concrete implementation plan for Service Infrastructure
- [Milestone v0.3.0](development/milestones/milestone_0_3_0.md) — Concrete implementation plan for Tier 2 Container Management
- [Milestone v0.4.0](development/milestones/milestone_0_4_0.md) — Audio Recording: Dual Stream, Profile Injection, Generic USB Fallback, Watchdog
- [Milestone v0.5.0](development/milestones/milestone_0_5_0.md) — Analysis & Backend Orchestration: Processor Service (Indexer + Janitor)
- [Milestone v0.6.0](development/milestones/milestone_0_6_0.md) — Processor Cloud Sync (Single-Target Upload Worker)
- [Milestone v0.7.0](development/milestones/milestone_0_7_0.md) — Gateway (Reverse Proxy)
- [Milestone v0.7.1](development/milestones/milestone_0_7_1.md) — DB-Viewer
- [Milestone v0.8.0](development/milestones/milestone_0_8_0.md) — BirdNET (On-device Avian Inference)
- [Milestone v0.8.1](development/milestones/milestone_0_8_1.md) — Field Hardening (patch release)
- [Milestone v0.9.0](development/milestones/milestone_0_9_0.md) — Station Data Foundation: naming, SQLite, migrations
- [Milestone v0.9.1](development/milestones/milestone_0_9_1.md) — Station Fixes
- [Milestone v0.9.2](development/milestones/milestone_0_9_2.md) — Pictures and Names
- [Milestone v0.10.0](development/milestones/milestone_0_10_0.md) — Station API: contract, authentication, three extensible roles
- [Milestone v0.11.0](development/milestones/milestone_0_11_0.md) — Web-Interface: Svelte single-page app
- [Milestone: Fleet Stage 1](development/milestones/milestone_fleet_stage_1.md) — Overview and alarm for several stations on `brain` *(begun; the roadmap assigns the version)*
- [Milestone v0.13.0](development/milestones/milestone_0_13_0.md) — Supervisor: native systemd units *(executed ahead of v0.12.0)*
- [Milestone v0.14.0](development/milestones/milestone_0_14_0.md) — Rollout & Updates: RAUC A/B OS image *(ADR-0044, deferred until after MVP)*
- [Milestone v0.12.0](development/milestones/milestone_0_12_0.md) — Secure Access: native HTTPS, optional Tailscale
- [Milestone v0.15.0](development/milestones/milestone_0_15_0.md) — Bats: on-device bat classification with a permissive model
- [Milestone v0.16.0](development/milestones/milestone_0_16_0.md) — Animal groups and sound classes: every class shown as what it is, noise, validation
- [Milestone v0.17.0](development/milestones/milestone_0_17_0.md) — Agent access: MCP for the station and the fleet server *(planned with ADR-0055)*
- [Milestone v1.0.0](development/milestones/milestone_1_0_0.md) — MVP: hardening, security and licensing review, field trial, operator docs
- [Milestone v1.2.0](development/milestones/milestone_1_2_0.md) — Weather: environmental data from weather services and sensors *(proposed with ADR-0053)*
- [Milestone Template](development/milestones/_template.md) — Template for new milestone documents
- [Service Blueprint](development/service_blueprint.md) — Mandatory patterns for new Python services
- [Testing Guide](development/testing.md)
- [Prior-Art Survey 2026-11](development/research/prior_art_2026_11.md) — Open-source stations, tools, models and standards Silvasonic can learn from or reuse
- [BSG-BAT Model Check 2026-12](development/research/bsg_bat_check_2026_12.md) — The bat model's files, its input rebuilt with NumPy, cost, and what is still open
- [Container Exit Inventory 2026-12](development/research/container_exit_inventory.md) — What of the station container stack and Redis remains, what replaces each test, and the Stage 2b removal package cut
- [Release Checklist](development/release_checklist.md) — Step-by-step guide for tagging a release

## User Stories

- [Controller](user_stories/controller.md) · [Recorder](user_stories/recorder.md)
- [BirdNET](user_stories/birdnet.md) · [Bats](user_stories/bats.md)
- [Processor](user_stories/processor.md) · [Gateway](user_stories/gateway.md)
- [Icecast](user_stories/icecast.md) · [Cloud Sync](user_stories/cloud_sync.md)
- [Web-Interface](user_stories/web_interface.md)
- [Dashboard](user_stories/dashboard.md) · [API](user_stories/api.md)

## Hardware

- [Hardware Specifications](hardware.md)
- [Microphone Profiles](arch/microphone_profiles.md)

## Reference

- [Glossary](glossary.md) — Canonical domain language definitions

