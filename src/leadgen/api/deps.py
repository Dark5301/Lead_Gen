from typing import Annotated

from fastapi import Depends, Request
from taskiq import AsyncBroker

from leadgen.services.deps import PipelineDeps


async def get_pipeline(request: Request) -> PipelineDeps:
    pipeline: PipelineDeps = request.app.state.pipeline
    return pipeline


async def get_broker(request: Request) -> AsyncBroker:
    broker: AsyncBroker = request.app.state.broker
    return broker


PipelineDep = Annotated[PipelineDeps, Depends(get_pipeline)]
BrokerDep = Annotated[AsyncBroker, Depends(get_broker)]
