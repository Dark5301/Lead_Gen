import uuid
from typing import Any

from taskiq import AsyncBroker
from taskiq.kicker import AsyncKicker

from leadgen.workers.names import TASK_CONTACTS, TASK_DISCOVER, TASK_RESEARCH_AGAIN


async def kick_discovery(broker: AsyncBroker, run_id: uuid.UUID) -> None:
    await AsyncKicker[Any, Any](
        TASK_DISCOVER,
        broker=broker,
        labels={},
    ).kiq(str(run_id))


async def kick_research_again(broker: AsyncBroker, lead_id: uuid.UUID) -> None:
    await AsyncKicker[Any, Any](
        TASK_RESEARCH_AGAIN,
        broker=broker,
        labels={},
    ).kiq(str(lead_id))


async def kick_contacts(broker: AsyncBroker, lead_id: uuid.UUID) -> None:
    await AsyncKicker[Any, Any](
        TASK_CONTACTS,
        broker=broker,
        labels={},
    ).kiq(str(lead_id))
