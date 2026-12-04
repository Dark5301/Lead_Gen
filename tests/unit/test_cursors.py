"""LG-011 U9: run cursors and lead cursors are not interchangeable."""

import base64
import uuid
from datetime import UTC, datetime

import pytest

from leadgen.domain.errors import InvalidCursorError
from leadgen.services.leads import _decode_cursor, _encode_cursor
from leadgen.services.runs import decode_run_cursor, encode_run_cursor

_AT = datetime(2026, 12, 4, 10, 30, 15, 123456, tzinfo=UTC)
_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


def test_run_cursor_round_trip() -> None:
    assert decode_run_cursor(encode_run_cursor(_AT, _ID)) == (_AT, _ID)


def test_a_lead_cursor_is_not_a_run_cursor() -> None:
    with pytest.raises(InvalidCursorError):
        decode_run_cursor(_encode_cursor(_AT, _ID))


def test_a_run_cursor_is_not_a_lead_cursor() -> None:
    with pytest.raises(InvalidCursorError):
        _decode_cursor(encode_run_cursor(_AT, _ID))


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b'{"c":"2026-12-04T10:30:00Z","i":"x","k":"run"}',
        b'{"c":"2026-12-04T10:30:00","i":"22222222-2222-2222-2222-222222222222",'
        b'"k":"run"}',
        b'{"c":"2026-12-04T10:30:00Z","i":"22222222-2222-2222-2222-222222222222",'
        b'"k":"lead"}',
        b'{"c":"2026-12-04T10:30:00Z","i":"22222222-2222-2222-2222-222222222222",'
        b'"k":"run","x":1}',
    ],
)
def test_tampered_run_cursors_are_rejected(payload: bytes) -> None:
    cursor = base64.urlsafe_b64encode(payload).decode().rstrip("=")

    with pytest.raises(InvalidCursorError):
        decode_run_cursor(cursor)


@pytest.mark.parametrize("cursor", ["%%%", "a", ""])
def test_garbage_run_cursors_are_rejected(cursor: str) -> None:
    with pytest.raises(InvalidCursorError):
        decode_run_cursor(cursor)
