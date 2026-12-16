# Milestone v0.17.0 — Agent Access

> **Target:** v0.17.0 — Agents read and act on the station and the fleet server through MCP, over the same contract as the web app, identified in every request
>
> **Status:** ⏳ Planned (2026-12-16) — Phases 0 and 1 before 2027-01-01, Phase 2 with Fleet Stage 4, Phases 3 and 4 before v1.0.0
>
> **References:** [ADR-0055](../../adr/0055-agent-native-access-mcp.md), [ADR-0032](../../adr/0032-api-first-station-contract.md), [ADR-0034](../../adr/0034-authentication-and-authorization.md), [ADR-0047](../../adr/0047-fleet-stage-1-status-reports.md), [ADR-0050](../../adr/0050-fleet-platform-identity-and-tenancy.md)

---

## Overview (TO-BE)

The decisions are ADR-0055's; this plan orders the work. The cheap parts that change the contract or the data model come first, because they are cheapest before continuous operation begins on 2027-01-01. Tools that only read follow; writes wait for ADR-0034's enforcement on the domain routes.

| Phase | What | Needs | When |
| --- | --- | --- | --- |
| 0 | Markers, agent identity, breaking-change report | nothing | by 2026-12-20 |
| 1 | Station: read tools | Phase 0 | by 2026-12-23 |
| 2 | Fleet server: read tools, acknowledge an alert | Phase 1 | with Fleet Stage 4, by 2026-12-28 |
| 3 | Station: write tools | ADR-0034 enforcement on domain routes | before v1.0.0 |
| 4 | Fleet server: writes and access beyond the tailnet | ADR-0050 identities | Fleet Stage 2 |

---

## Phase 0: The Contract Knows Agents (by 2026-12-20)

**Goal:** every operation says what an agent may do, every change says whether an agent made it, and a breaking change of either contract is reported.

### Tasks

- [ ] `x-agent: read | write | human` on every operation of `docs/api/openapi.yaml` and `docs/api/fleet-openapi.yaml`, with the `human` list of ADR-0055 §2.2; a contract test refuses an operation without it
- [ ] API tokens gain `agent: true` (created by a person, `read_only` by default); the API refuses a `human` operation for an agent token with a problem that names the reason
- [ ] The audit log records the channel (`web`, `api`, `agent`, `system`, `fleet`); a review made through an agent token is stored as an agent's review — one migration
- [ ] The breaking-change report of ADR-0032's amendment in CI for both contracts (report only for the Station API before v1.0.0; refusing for the fleet report contract)

### Test

- [ ] Contract test over both documents; unit tests for the refusal of `human` operations and for the audit channel; migration test from the last released schema

---

## Phase 1: Station — Read Tools (by 2026-12-23)

**Goal:** an assistant answers what a station heard, when, how sure, and how the station is doing.

### Tasks

- [ ] Package `silvasonic.mcp`, mounted by the Station API at `/api/v1/mcp` (Streamable HTTP), accepting agent tokens only, calling operations through the API's own app
- [ ] Read tools for the common questions: station status and alerts, microphones, detections by time, species, group and confidence, species lists and counts, a recording's and a detection's details with a clip address, coverage
- [ ] `GET /info` lists `mcp` among its capabilities
- [ ] Stdio bridge `silvasonic-mcp` for local agents (where it ships: ADR-0055 §5)
- [ ] The memory of the API process with the endpoint stays within its limit ([ADR-0020](../../adr/0020-resource-limits-qos.md))

### Test

- [ ] Integration: an MCP client lists the tools and answers a seeded question; an agent token that is `read_only` cannot reach a write; a session cookie and a non-agent token are refused at the endpoint; every call appears in the audit log as `agent` where it changes something

---

## Phase 2: Fleet Server — Read Tools (with Fleet Stage 4)

**Goal:** one assistant sees every station.

### Tasks

- [ ] The fleet server mounts `silvasonic.mcp` on its admin listener with its own contract: stations, a station's detail and timeline, alerts; acknowledging an alert as the only write
- [ ] Served only behind the Console's gate (the tailnet), until ADR-0050

### Test

- [ ] Integration against the fleet server with two seeded stations: a question about both is answered; the public listener serves no MCP

---

## Phase 3: Station — Write Tools (before v1.0.0)

**Goal:** an agent reviews detections, acknowledges alerts and changes settings that do not touch capture, visible as an agent's acts.

### Tasks

- [ ] Write tools for the operations marked `write`, with confirmation hints; none for `human`
- [ ] The web app shows agent tokens, their last use and the audit entries of each

### Test

- [ ] End-to-end: a person creates an agent token with write access, an agent reviews a detection, the audit log and the detection show it as an agent's review

---

## Phase 4: Fleet Server — Writes (Fleet Stage 2)

Follows ADR-0050's identities: agent tokens of a person of an organisation, the same markers and audit channel.
