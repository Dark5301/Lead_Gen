from typing import Final

TASK_DISCOVER: Final[str] = "leadgen.discover_run"
TASK_QUALIFY: Final[str] = "leadgen.enrich_and_qualify"
TASK_INDEX: Final[str] = "leadgen.index_lead"
TASK_CONTACTS: Final[str] = "leadgen.enrich_contacts"
TASK_SWEEP: Final[str] = "leadgen.sweep_stale"
TASK_PURGE: Final[str] = "leadgen.purge_contacts"

DISCOVER_TIMEOUT_S: Final[int] = 600
QUALIFY_TIMEOUT_S: Final[int] = 600
INDEX_TIMEOUT_S: Final[int] = 120
CONTACTS_TIMEOUT_S: Final[int] = 180
SWEEP_TIMEOUT_S: Final[int] = 120
PURGE_TIMEOUT_S: Final[int] = 300
# Daily, outside busy hours (UTC).
PURGE_CRON: Final[str] = "23 3 * * *"
