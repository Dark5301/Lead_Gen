from taskiq import TaskiqScheduler
from taskiq.abc.schedule_source import ScheduleSource
from taskiq.schedule_sources import LabelScheduleSource

from leadgen.config.settings import get_settings
from leadgen.config.telemetry import configure_telemetry
from leadgen.workers.broker import broker

configure_telemetry(get_settings(), process="scheduler")

_schedule_source: ScheduleSource = broker.state.schedule_source

scheduler = TaskiqScheduler(
    broker,
    sources=[LabelScheduleSource(broker), _schedule_source],
)
