# Fleet-Agent

> **Status:** partial (fleet stage 1; the roadmap assigns the version) · **Tier:** 1, optional (compose profile `fleet`) · **Port:** 9300 (health, internal only)

Reads the Station API once a minute and posts one status report to a fleet server with the station token ([ADR-0047](../adr/0047-fleet-stage-1-status-reports.md), *proposed*). A station without a fleet server does not run it.
→ Full documentation: [services/fleet-agent/README.md](https://github.com/kyellsen/silvasonic/blob/main/services/fleet-agent/README.md)
