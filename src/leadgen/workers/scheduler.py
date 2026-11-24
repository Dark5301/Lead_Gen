from taskiq import TaskiqScheduler
from taskiq.abc.schedule_source import ScheduleSource
from taskiq.schedule_sources import LabelScheduleSource

from leadgen.workers.broker import broker

_schedule_source: ScheduleSource = broker.state.schedule_source

scheduler = TaskiqScheduler(
    broker,
    sources=[LabelScheduleSource(broker), _schedule_source],
)
