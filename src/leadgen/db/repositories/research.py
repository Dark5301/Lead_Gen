"""Finished researches of leads (LG-020)."""

import uuid
from typing import Final

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.db.models import LeadResearch
from leadgen.domain.company_research import ResearchMode, ResearchTrigger
from leadgen.domain.enums import LeadStatus
from leadgen.domain.research_schemas import ResearchRecord

_LATEST: Final = (LeadResearch.created_at.desc(), LeadResearch.id.desc())


class ResearchRepository:
    """
    Database operations for finished researches.

    Never commits, rolls back, or closes the session; the caller owns the
    transaction. Never logs: rows hold claims and quotes from web pages.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        lead_id: uuid.UUID,
        *,
        trigger: ResearchTrigger,
        mode: ResearchMode,
        record: ResearchRecord | None,
        before: tuple[LeadStatus, int | None],
        after: tuple[LeadStatus, int | None],
    ) -> None:
        """
        One finished research. ``record`` is None in pages mode, which has no pieces;
        ``before`` and ``after`` are the status and the score of the lead.
        """
        values: dict[str, object] = {
            "lead_id": lead_id,
            "trigger": trigger,
            "mode": mode,
            "status_before": before[0],
            "score_before": before[1],
            "status_after": after[0],
            "score_after": after[1],
        }
        if record is not None:
            stored = record.model_dump(mode="json")
            tokens = record.tokens
            values |= {
                "pieces": stored["pieces"],
                "searches": stored["searches"],
                "domains": stored["domains"],
                "credits_used": record.credits_used,
                "credits_at_last_fact": record.credits_at_last_fact,
                "stop_reason": record.stop_reason,
                "model": record.model,
                "prompt_version": record.prompt_version,
                "research_input_tokens": tokens.research.input,
                "research_output_tokens": tokens.research.output,
                "check_model": tokens.checks.model,
                "check_input_tokens": tokens.checks.input,
                "check_output_tokens": tokens.checks.output,
            }
        await self._session.execute(insert(LeadResearch).values(**values))

    async def latest(self, lead_id: uuid.UUID) -> LeadResearch | None:
        return await self._session.scalar(
            select(LeadResearch)
            .where(LeadResearch.lead_id == lead_id)
            .order_by(*_LATEST)
            .limit(1)
        )


__all__ = ["ResearchRepository"]
