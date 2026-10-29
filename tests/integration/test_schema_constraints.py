import re

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.db.engine import session_scope
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.schemas import (
    DOMAIN_MAX_CHARS,
    DOMAIN_PATTERN,
    SCORE_MAX,
    SCORE_MIN,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]

_LOOKAHEAD = f"^(?=.{{1,{DOMAIN_MAX_CHARS}}}$)"


async def _constraint_def(factory: Factory, name: str) -> str:
    async with session_scope(factory) as s:
        definition = await s.scalar(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"
            ),
            {"n": name},
        )
    assert definition is not None, f"constraint {name} not found"
    return str(definition)


async def test_domain_check_matches_schema_pattern(session_factory: Factory) -> None:
    definition = await _constraint_def(session_factory, "ck_leads_domain_normalized")
    assert DOMAIN_PATTERN.replace("^", _LOOKAHEAD, 1) in definition


async def test_score_check_matches_schema_bounds(session_factory: Factory) -> None:
    definition = await _constraint_def(session_factory, "ck_leads_score_range")
    assert f">= {SCORE_MIN}" in definition
    assert f"<= {SCORE_MAX}" in definition


@pytest.mark.parametrize(
    ("constraint", "enum_cls"),
    [
        ("ck_leads_status_valid", LeadStatus),
        ("ck_runs_status_valid", RunStatus),
    ],
)
async def test_status_checks_list_every_enum_value(
    session_factory: Factory,
    constraint: str,
    enum_cls: type[LeadStatus] | type[RunStatus],
) -> None:
    definition = await _constraint_def(session_factory, constraint)
    literals = re.findall(r"'([^']*)'", definition)
    assert set(literals) == {member.value for member in enum_cls}
    assert len(literals) == len(enum_cls)
