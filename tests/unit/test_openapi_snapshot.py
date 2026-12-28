"""LG-012: the OpenAPI snapshot the frontend is tested against must be current."""

import json
from pathlib import Path

from scripts.export_openapi import SNAPSHOT_PATH, main, render_openapi

# Every upstream operation the frontend's BFF can reach.
_BFF_OPERATIONS = {
    ("/healthz", "get"),
    ("/readyz", "get"),
    ("/v1/meta", "get"),
    ("/v1/runs", "get"),
    ("/v1/runs", "post"),
    ("/v1/runs/{run_id}", "get"),
    ("/v1/leads", "get"),
    ("/v1/leads/search", "get"),
    ("/v1/leads/export", "get"),
    ("/v1/leads/{lead_id}/detail", "get"),
    ("/v1/leads/{lead_id}/research-again", "post"),
    ("/v1/research-again", "get"),
    ("/v1/leads/{lead_id}/contacts", "get"),
    ("/v1/leads/{lead_id}/contacts/request", "post"),
    ("/v1/leads/{lead_id}/contacts/{contact_id}", "delete"),
    ("/v1/leads/{lead_id}/contacts/site/{item_id}", "delete"),
}


def test_snapshot_matches_the_application() -> None:
    assert SNAPSHOT_PATH.read_text(encoding="utf-8") == render_openapi(), (
        "run: uv run python scripts/export_openapi.py"
    )


def test_snapshot_holds_every_operation_the_bff_calls() -> None:
    paths = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))["paths"]

    missing = {
        (path, method)
        for path, method in _BFF_OPERATIONS
        if method not in paths.get(path, {})
    }
    assert missing == set()


def test_check_mode_detects_a_stale_snapshot(tmp_path: Path) -> None:
    target = tmp_path / "openapi.json"

    assert main(["--check", "--output", str(target)]) == 1
    assert main(["--output", str(target)]) == 0
    assert main(["--check", "--output", str(target)]) == 0
