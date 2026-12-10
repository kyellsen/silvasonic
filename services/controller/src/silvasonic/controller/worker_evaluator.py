"""System Worker Evaluator for Tier 2 singleton containers (ADR-0029)."""

from __future__ import annotations

from typing import Any

import structlog
from silvasonic.controller.birdnet_model import (
    BirdnetChoice,
    BirdnetEnvConfig,
    choose,
    host_memory_mib,
    mib,
    worker_environment,
)
from silvasonic.controller.container_spec import (
    RecorderEnvConfig,
    Tier2ServiceSpec,
    build_worker_spec,
)
from silvasonic.controller.worker_registry import SYSTEM_WORKERS, BackgroundWorker
from silvasonic.core.database.models.system import Module, SettingsSection
from silvasonic.core.schemas.settings import BirdnetSettings, valid_section
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()

BIRDNET = "birdnet"


class SystemWorkerEvaluator:
    """Evaluate which singleton background workers should be running.

    Queries the ``modules`` table for switched-on modules (enabled=True)
    and cross-references with the static ``SYSTEM_WORKERS`` registry to
    generate operational container specs. Modules that no Tier 2 worker
    implements (e.g. ``cloud_sync``, run by the Processor) are ignored.

    The BirdNET worker's model and limit are chosen together from its
    ``model`` setting (``birdnet_model``); the choice is logged when it
    changes, not in every cycle.
    """

    #: The BirdNET choice last logged.  A class default, so a subclass
    #: with an ``__init__`` of its own (the tests') needs none.
    _birdnet_choice: BirdnetChoice | None = None
    _host_mib: int | None = None

    async def evaluate(self, session: AsyncSession) -> list[Tier2ServiceSpec]:
        """Query enabled modules and build Tier2ServiceSpecs.

        Returns:
            List of specs for Tier 2 background worker containers.
        """
        stmt = select(Module.id).where(Module.enabled.is_(True))
        result = await session.execute(stmt)
        enabled_ids = set(result.scalars().all())

        specs: list[Tier2ServiceSpec] = []

        for worker in SYSTEM_WORKERS:
            if worker.name in enabled_ids:
                try:
                    if worker.name == BIRDNET:
                        spec = await self._birdnet_spec(session, worker, enabled_ids)
                    else:
                        spec = build_worker_spec(worker)
                    specs.append(spec)
                except Exception:
                    log.exception(
                        "worker_evaluator.spec_build_failed",
                        worker=worker.name,
                    )

        log.debug("worker_evaluator.evaluated", eligible_count=len(specs))
        return specs

    async def _birdnet_spec(
        self, session: AsyncSession, worker: BackgroundWorker, enabled_ids: set[Any]
    ) -> Tier2ServiceSpec:
        """The BirdNET worker with the model its setting resolves to, and that model's limit."""
        stored = await session.get(SettingsSection, BIRDNET)
        # A value the model rejects is the worker's to report; here it is the default.
        settings, _ = valid_section(BirdnetSettings, stored.value if stored else {}, None)
        if self._host_mib is None:
            self._host_mib = host_memory_mib()
        others = sum(
            mib(other.memory_limit)
            for other in SYSTEM_WORKERS
            if other.name != BIRDNET and other.name in enabled_ids
        )
        choice = choose(
            settings.model,
            host_mib=self._host_mib,
            recorder_limit_mib=mib(RecorderEnvConfig().RECORDER_MEMORY_LIMIT),
            other_workers_mib=others,
            override=BirdnetEnvConfig().BIRDNET_MEMORY_LIMIT,
        )
        if choice != self._birdnet_choice:
            self._birdnet_choice = choice
            log.info(
                "birdnet.model_chosen",
                setting=choice.setting,
                model=choice.model,
                memory_limit=choice.memory_limit,
                budget_mib=choice.budget_mib,
                host_mib=self._host_mib,
                limit_overridden=choice.overridden,
            )
        return build_worker_spec(
            worker,
            memory_limit=choice.memory_limit,
            extra_environment=worker_environment(choice),
        )
