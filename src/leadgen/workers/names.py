from pathlib import Path
from typing import Final

TASK_DISCOVER: Final[str] = "leadgen.discover_run"
TASK_QUALIFY: Final[str] = "leadgen.enrich_and_qualify"
TASK_RESEARCH_AGAIN: Final[str] = "leadgen.research_again"
TASK_INDEX: Final[str] = "leadgen.index_lead"
TASK_CONTACTS: Final[str] = "leadgen.enrich_contacts"
TASK_SWEEP: Final[str] = "leadgen.sweep_stale"
TASK_PURGE: Final[str] = "leadgen.purge_contacts"

# Room for models that think for minutes: up to three requests of 300 s, and the
# searches and follow-up calls around them (LG-018).
DISCOVER_TIMEOUT_S: Final[int] = 1200
# In agent mode a company is researched for up to 20 minutes before it is scored
# (LG-020); tests/unit/test_worker_settings.py adds up every step.
QUALIFY_TIMEOUT_S: Final[int] = 2700
# The same steps as the first research of a lead.
RESEARCH_AGAIN_TIMEOUT_S: Final[int] = QUALIFY_TIMEOUT_S
INDEX_TIMEOUT_S: Final[int] = 120
CONTACTS_TIMEOUT_S: Final[int] = 180
SWEEP_TIMEOUT_S: Final[int] = 120
PURGE_TIMEOUT_S: Final[int] = 300
# Daily, outside busy hours (UTC).
PURGE_CRON: Final[str] = "23 3 * * *"

# Touched by the worker heartbeat; the compose health check reads its mtime.
HEARTBEAT_PATH: Final = Path("/tmp/leadgen-worker.heartbeat")  # noqa: S108 - container-local tmp, not shared


def sweep_cron(interval_minutes: int) -> str:
    """Cron for the sweeper; hourly is the portable "0 * * * *", not "*/60"."""
    return "0 * * * *" if interval_minutes == 60 else f"*/{interval_minutes} * * * *"
