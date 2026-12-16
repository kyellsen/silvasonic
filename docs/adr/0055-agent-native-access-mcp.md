# ADR-0055: Agent-Native Access — MCP for the Station and the Fleet Server

> **Status:** Accepted (direction, by the owner, 2026-12-16) • **Date:** 2026-12-16 • The open points of §5 are decided in the review of [Milestone v0.17.0](../development/milestones/milestone_0_17_0.md) Phase 0.

## 1. Context & Problem

A person asks a station or the fleet things like: what did station X hear last night, which bat calls above 30 % confidence came in this week, why is a station degraded. An assistant (an "agent") should answer them, and later act on the answer: review a detection, acknowledge an alert, change a setting. The owner decided on 2026-12-16 that agents are first-class clients of Silvasonic, for reading **and** writing, on the station **and** on the fleet server, built in from now on rather than added at the end.

What exists (AS-IS on 2026-12-16):

*   **The contract is ready for machine clients.** [`docs/api/openapi.yaml`](../api/openapi.yaml) is written by hand and is the source of truth ([ADR-0032](0032-api-first-station-contract.md)): descriptions on almost every operation and field, examples, RFC 9457 problems, and an `x-maturity` marker per operation (76 `core`, 19 `planned`). Neither service generates a second document (`openapi_url=None`); tests check every response against the YAML file. The fleet server has its own contract, [`docs/api/fleet-openapi.yaml`](../api/fleet-openapi.yaml).
*   **Tokens fit agents.** [ADR-0034](0034-authentication-and-authorization.md) gives API tokens (`sst_`) a role, an expiry and an optional `read_only` restriction; writes on domain routes sit behind `SILVASONIC_API_WRITES_ENABLED`; user, role and password changes require an interactive session (`session_required`). An audit log records actor, action and outcome.
*   **Missing:** no MCP server on either side, and none planned; the audit log cannot tell an agent from a script (`actor.type` is `user`, `token`, `system` or `fleet`); no operation says whether an agent may call it; no tool reports a breaking change of the contract (ADR-0032 forbids one within `/api/v1` but nothing checks it).

An outside review of the same day reached the same list. It rated the contract work as strong and named MCP, agent marking, open-data formats and a breaking-change check as the gaps.

## 2. Decision

**We chose:** the Model Context Protocol (MCP) as a core interface of the station and of the fleet server, built as a thin projection of each one's HTTP contract, with agents identified in every request and a set of acts that stay with people.

### 2.1 One contract, two doors

*   The HTTP API stays the only way into a station or the fleet server. The MCP server is a projection of it: every MCP tool calls an operation of `/api/v1` (or of the fleet contract) through the service's own ASGI app, so authentication, validation, write switches, problems and the audit log are the API's. The MCP server never reads the database, a status file or a recording directly, and no capability exists only in MCP.
*   One package, `silvasonic.mcp`, serves both: the Station API and the fleet server mount it beside their routes, each with its own contract.
*   **Transport:** Streamable HTTP at `/api/v1/mcp` on the station and on the fleet server's admin listener. A local agent without HTTP support uses a small stdio bridge (`silvasonic-mcp`) that forwards to that endpoint with a token. No second listener, no second port.

### 2.2 The contract says what an agent may do

*   Every operation of both contracts carries `x-agent`:
    *   `read` — an agent may call it with any token;
    *   `write` — an agent may call it with a token that is not `read_only`, within its role;
    *   `human` — an agent never calls it; the API refuses it for an agent token with a problem that names the reason, and the MCP server offers no tool for it.
*   A contract test refuses an operation without the marker, so a new operation cannot be added without deciding it.
*   **Kept for people (`human`) from the start:** setup, users, roles, passwords and the creation or revocation of any token (already `session_required`); deleting recordings, detections or audio; switching a microphone or the Recorder off, or anything else that stops capture (Data Capture Integrity, AGENTS.md §1); network, update and rollback actions; changing retention thresholds downwards. On the fleet server: removing a station and creating or revoking station tokens.
*   Tools are not generated one-to-one from all operations: a curated set, named for the questions people ask, each built from one or a few operations marked `read` or `write`, carries the operation's description and allowed values. MCP's tool annotations follow the marker (`readOnlyHint` for `read`; `destructiveHint` where the operation changes or removes data).

### 2.3 Agents are identified

*   An **agent token** is an API token with the property `agent: true`, created by a person in the web app, shown once, with its own role (at most the person's), `read_only` by default and an expiry. The MCP endpoint accepts only agent tokens; a person's ordinary token or session is refused there, so every MCP request is an agent's.
*   The audit log records the channel of every change: `web`, `api`, `agent`, `system` or `fleet`. An entry made through an agent token is `agent`, with the token's prefix and the person who created it.
*   **An agent's review never counts as a person's.** A detection reviewed through an agent token is stored as reviewed by an agent; exports that promise verified data (GBIF, §2.5) take only a person's review.

### 2.4 The fleet server

*   Read tools across all stations (status, alerts, detection timelines, station detail) come first, on the admin listener, behind the same gate as the Console ([ADR-0047 §2.7](0047-fleet-stage-1-status-reports.md#27-server-and-console)): the tailnet. Until the fleet server knows people ([ADR-0050](0050-fleet-platform-identity-and-tenancy.md)), it serves only `read` tools and acknowledging an alert.
*   Writes beyond that, and access from outside the tailnet, follow ADR-0050's identities, with the same `x-agent` markers and audit channel.

### 2.5 What makes an agent effective beyond MCP

*   Every problem names the allowed values or the next step, so an agent can correct its call without a person.
*   `GET /info` lists `mcp` among its capabilities once the endpoint is served.
*   Breaking changes are found by a tool ([ADR-0032](0032-api-first-station-contract.md), amended on the same day): an agent written against a release keeps working.
*   Open-data exports ([Darwin Core Archive](https://dwc.tdwg.org/) for GBIF, [Camtrap DP](https://github.com/tdwg/camtrap-dp) with its bioacoustics extension once released) are how agents and researchers find the data outside a station. They are planned in the roadmap (v1.7.0); what they need from the station's data model is checked before continuous operation begins, because a missing field cannot be filled in for data already recorded.

## 3. Options Considered

*   **No MCP; agents read the OpenAPI document and call the API directly.** Rejected: the contract is good enough for that, but an agent then sees 95 operations without guidance, nothing identifies it, and nothing keeps it from the acts that belong to people.
*   **A separate MCP service with its own queries.** Rejected: a second way into the data with its own rules is a second contract that drifts, and on a Raspberry Pi with 4 GB another long-running process costs memory the Recorder may need ([ADR-0020](0020-resource-limits-qos.md)).
*   **Generate one tool per operation automatically.** Rejected for the tool list: too many tools cost an agent's context and hide the useful ones. The markers are generated and tested; the tools are chosen.
*   **Fleet server only, because all stations meet there.** Rejected: a station must work offline (ADR-0034), and a person on site with a local assistant asks the station.
*   **Build it after v1.0.0.** Rejected by the owner: what an agent may do is part of every operation's design, and the audit channel and the review rule change the data model, which is cheapest before continuous operation begins on 2027-01-01.

## 4. Consequences

*   **Positive:** one contract serves the web app, scripts and agents; every agent act is visible in the audit log; the acts that stop capture or remove data stay with people by construction; open-data and breaking-change work get an owner.
*   **Negative:** every new operation needs an `x-agent` decision and, where it is useful to agents, a tool; the MCP SDK becomes a dependency of the Station API and the fleet server (AGENTS.md §5, added by the owner on 2026-12-16); a migration adds the audit channel and the agent flag of tokens and reviews.
*   **Plan:** [Milestone v0.17.0 — Agent Access](../development/milestones/milestone_0_17_0.md). Phases 0 and 1 (markers, agent identity, breaking-change report, station read tools) before 2027-01-01; the fleet's read tools with Fleet Stage 4; writes after ADR-0034's enforcement on domain routes, before v1.0.0.

## 5. Open Points

*   The pinned version of the MCP SDK (`mcp`, MIT; in AGENTS.md §5 since 2026-12-16) — chosen in Phase 1.
*   Whether the stdio bridge ships in the station release or only as a workstation tool.
*   Rate limits per agent token, and whether an agent token may be bound to one network (the tailnet).
*   The exact list of fleet tools for Phase 2.
