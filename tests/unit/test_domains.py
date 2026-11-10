import subprocess
import sys

import pytest
from pydantic import TypeAdapter

from leadgen.domain.schemas import MAX_RAW_DOMAIN_CHARS, NormalizedDomain
from leadgen.utils.domains import (
    PLATFORM_DOMAINS,
    is_platform_domain,
    normalize_domain,
    normalize_many,
    warm_psl,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://www.Example.com/path?x=1", "example.com"),
        ("EXAMPLE.COM", "example.com"),
        ("blog.example.co.uk", "example.co.uk"),
        ("example.com.", "example.com"),
        ("https://user:pw@example.com:8080/x", "example.com"),
        ("user:pw@acme.com", "acme.com"),
        ("foo.github.io", "foo.github.io"),
        ("bücher.de", "xn--bcher-kva.de"),
        ("", None),
        ("   ", None),
        ("localhost", None),
        ("nodot", None),
        ("192.168.0.1", None),
        ("[::1]", None),
        ("-bad-.com", None),
        ("exa mple.com", None),
        ("co.uk", None),
        ("a" * (MAX_RAW_DOMAIN_CHARS + 1), None),
    ],
)
def test_normalize_domain(raw: str, expected: str | None) -> None:
    assert normalize_domain(raw) == expected


def test_platform_domains_are_valid_and_stable() -> None:
    adapter = TypeAdapter(NormalizedDomain)
    for d in PLATFORM_DOMAINS:
        assert adapter.validate_python(d) == d
        assert normalize_domain(d) == d


def test_normalize_many_dedupes_and_rejects() -> None:
    accepted, rejected = normalize_many(
        ["Example.com", "https://example.com/a", "blog.example.com", "localhost"]
    )
    assert accepted == ["example.com"]
    assert rejected == ["localhost"]


def test_normalize_many_truncates_rejected() -> None:
    _, rejected = normalize_many(["x" * (MAX_RAW_DOMAIN_CHARS + 500)])
    assert len(rejected) == 1
    assert len(rejected[0]) <= MAX_RAW_DOMAIN_CHARS


def test_is_platform_domain() -> None:
    assert is_platform_domain("linkedin.com")
    assert not is_platform_domain("example.com")


def test_warm_psl_runs() -> None:
    warm_psl()


def test_import_is_pure_and_psl_is_lazy() -> None:
    code = (
        "import sys\n"
        "import leadgen.utils.domains as d\n"
        "bad = [m for m in sys.modules if m.split('.')[0] == 'httpx'"
        " or m.startswith(('leadgen.db', 'leadgen.workers'))]\n"
        "assert not bad, bad\n"
        "assert d._psl.cache_info().currsize == 0\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603
