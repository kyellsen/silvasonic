# silvasonic-weather

> **Status:** partial (package skeleton and pinned dependency only; no job runs yet) · **Tier:** 2 · **Instances:** Single · **Port:** none

**AS-IS:** The package exists so that its one third-party dependency, `wetterdienst`, is pinned in the lock file. It holds no code that runs and is part of no release.
**TO-BE:** A short-lived fetch job that reads a weather service and stores its values through core's environment writer. Decision and data model: [ADR-0053](../../docs/adr/0053-environmental-data-model-and-sources.md); plan: [Milestone v1.2.0](../../docs/development/milestones/milestone_1_2_0.md).
