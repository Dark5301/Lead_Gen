"""Instrument a real engine: mocked tests missed a boot-time version check."""

import os
import subprocess
import sys

_SCRIPT = """
from sqlalchemy.ext.asyncio import create_async_engine

from leadgen.config.telemetry import instrument_engine

instrument_engine(create_async_engine("postgresql+asyncpg://user:pw@localhost:1/db"))
"""


def test_instrument_engine_accepts_the_installed_sqlalchemy() -> None:
    # A subprocess, because instrumentation patches SQLAlchemy process-wide.
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _SCRIPT],
        env=os.environ | {"LOGFIRE_IGNORE_NO_CONFIG": "1"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 0, done.stderr
