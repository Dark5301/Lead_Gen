import logging
from importlib.metadata import version

from redis.exceptions import RedisError

from leadgen.domain.schemas import BudgetUsage, SystemMeta
from leadgen.services.deps import PipelineDeps

_DISTRIBUTION = "lead-gen"

_logger = logging.getLogger(__name__)


async def get_meta(deps: PipelineDeps) -> SystemMeta:
    """Non-secret facts about the running system. Budgets are None without Redis."""
    settings = deps.settings
    budgets: list[BudgetUsage] | None
    try:
        budgets = await deps.budget.usage()
    except RedisError as exc:
        _logger.warning("failed to read budgets error_type=%s", type(exc).__name__)
        budgets = None
    return SystemMeta(
        environment=settings.app.environment,
        version=version(_DISTRIBUTION),
        llm_model=settings.llm.model,
        embedding_model=settings.embedding.model,
        collection_name=settings.qdrant.collection_name,
        contacts_enabled=settings.contacts.enabled,
        contacts_verifier=settings.contacts.verifier,
        contacts_retention_days=settings.contacts.retention_days,
        budgets=budgets,
    )


__all__ = ["get_meta"]
