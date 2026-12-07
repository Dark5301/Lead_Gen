"""LG-013 U31 (R24): fail once ``skip_dep_check=True`` is no longer needed."""

from importlib.metadata import requires, version

from packaging.requirements import Requirement


def test_skip_dep_check_is_still_needed() -> None:
    reqs = [
        Requirement(r)
        for r in requires("opentelemetry-instrumentation-sqlalchemy") or []
    ]
    sqla = next(
        r
        for r in reqs
        if r.name == "sqlalchemy"
        and r.marker is not None
        and r.marker.evaluate({"extra": "instruments"})
    )

    assert not sqla.specifier.contains(version("sqlalchemy"), prereleases=True), (
        "instrumentation now supports the installed SQLAlchemy: remove "
        "skip_dep_check=True from config/telemetry.instrument_engine and delete "
        "this test"
    )
