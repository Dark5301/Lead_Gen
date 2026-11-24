import uuid
from typing import Any

from taskiq import AsyncBroker
from taskiq.kicker import AsyncKicker

from leadgen.workers.names import TASK_DISCOVER


async def kick_discovery(broker: AsyncBroker, run_id: uuid.UUID) -> None:
    await AsyncKicker[Any, Any](
        TASK_DISCOVER,
        broker=broker,
        labels={},
    ).kiq(str(run_id))
