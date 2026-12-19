"""Compare page URLs by the page they mean, not by how they are written."""

from typing import Final
from urllib.parse import parse_qsl, urlencode, urlsplit

_DEFAULT_PORTS: Final[frozenset[int]] = frozenset({80, 443})
_TRACKING_PREFIX: Final = "utm_"
_TRACKING_PARAMS: Final[frozenset[str]] = frozenset({"gclid", "fbclid", "msclkid"})


def _is_tracking(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith(_TRACKING_PREFIX) or lowered in _TRACKING_PARAMS


def url_key(url: str) -> str:
    """
    A key that is equal for two spellings of one page's URL.

    Ignores the scheme, a leading ``www.``, a default port, the fragment, a
    trailing slash and tracking parameters. The path keeps its case. A URL that
    cannot be parsed is its own key.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return url
    host = (parts.hostname or "").rstrip(".").removeprefix("www.")
    if port is not None and port not in _DEFAULT_PORTS:
        host = f"{host}:{port}"
    query = urlencode(
        [
            (name, value)
            for name, value in parse_qsl(parts.query, keep_blank_values=True)
            if not _is_tracking(name)
        ]
    )
    path = parts.path.rstrip("/")
    return f"{host}{path}?{query}" if query else f"{host}{path}"


__all__ = ["url_key"]
