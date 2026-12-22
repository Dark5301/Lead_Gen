"""Runs in a child process, so a test sees the logging a real worker child has."""

import logging
import sys

LEADGEN_LINE = "a leadgen info line"
HTTPX_LINE = "GET https://api.example.com/?email=jane@example.com"


def log_in_child(path: str, *, calls: int, root_handler: bool) -> None:
    """Configure logging ``calls`` times, log, and leave all output in ``path``."""
    with open(path, "w", encoding="utf-8") as out:
        # Every handler made from here on, and the last-resort one, writes to it.
        sys.stderr = out
        root = logging.getLogger()
        if root.handlers:
            raise RuntimeError("the child must start without a root handler")
        if root_handler:
            root.addHandler(logging.StreamHandler())

        from leadgen.workers.lifecycle import configure_worker_logging

        for _ in range(calls):
            configure_worker_logging()

        logging.getLogger("leadgen.services.discovery").info(LEADGEN_LINE)
        logging.getLogger("httpx").info(HTTPX_LINE)
        ours = logging.getLogger("leadgen")
        print(
            f"handlers={len(ours.handlers)} propagate={ours.propagate} "
            f"root={logging.getLevelName(root.level)}",
            file=out,
        )
