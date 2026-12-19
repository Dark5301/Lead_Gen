import hashlib
import re
import unicodedata
from typing import Final

# Matches "(...)" and allows ONE level of nested parentheses inside,
# e.g. (https://en.wikipedia.org/wiki/Python_(language))
_PARENS = r"\((?:[^()]|\([^()]*\))*\)"

_PUNCT_MAP = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
    }
)


def strip_markdown_noise(md: str) -> str:
    """Remove markdown noise: comments, images, data URIs and link URLs."""
    # 1. HTML comments (DOTALL lets them span several lines)
    md = re.sub(r"<!--.*?-->", "", md, flags=re.DOTALL)

    # 2. Image embeds: ![alt](url)
    md = re.sub(rf"!\[[^\]]*\]{_PARENS}", "", md)

    # 3. Links: [text](url) -> text
    md = re.sub(rf"\[([^\]]*)\]{_PARENS}", r"\1", md)

    # 4. Leftover bare data URIs
    md = re.sub(r"\bdata:\w+/[^\s)\"']+", "", md)

    # 5. Trailing whitespace on every line
    md = re.sub(r"[^\S\n]+$", "", md, flags=re.MULTILINE)

    # 6. Three or more newlines -> exactly two
    return re.sub(r"\n{3,}", "\n\n", md)


def truncate(text: str, max_chars: int) -> str:
    """Truncate text without splitting words where possible."""

    if max_chars < 1:
        raise ValueError(f"max_chars must be at least 1, got {max_chars}")

    if len(text) <= max_chars:
        return text

    window = text[:max_chars]

    last_space_index = -1

    for i in range(len(window) - 1, -1, -1):
        if window[i].isspace():
            last_space_index = i
            break

    if last_space_index >= int(0.9 * max_chars):
        return text[:last_space_index]

    return window


def normalize_for_match(text: str) -> str:
    """Flatten text for reliable string comparison."""

    text = unicodedata.normalize("NFKC", text)

    text = text.casefold()

    text = text.translate(_PUNCT_MAP)

    text = re.sub(r"\s+", " ", text)

    text = text.strip()

    return text


def normalize_for_compliance(text: str) -> str:
    """
    Flatten text into space-separated words for compliance phrase matching.

    Runs ``normalize_for_match``, then treats every character that is not a
    letter, number or combining mark as a word break.
    """
    chars = (
        char if unicodedata.category(char)[0] in "LMN" else " "
        for char in normalize_for_match(text)
    )
    return " ".join("".join(chars).split())


_EMPHASIS_RE: Final = re.compile(r"[*_]+")


def normalize_for_quote(text: str) -> str:
    """
    Flatten text for grounding checks (quote against page text).

    Runs ``normalize_for_match``, then removes markdown emphasis markers
    (runs of ``*`` and ``_``) and collapses whitespace again. The quote and
    the text it is checked against must both go through this function.
    """
    text = _EMPHASIS_RE.sub("", normalize_for_match(text))

    return re.sub(r"\s+", " ", text).strip()


# The line that stands where text was cut from a page (see utils/trim.py).
GAP_MARKER: Final[str] = "[…]"
_NORMALIZED_GAP_MARKER: Final[str] = normalize_for_quote(GAP_MARKER)


def has_gap_marker(quote: str) -> bool:
    """Whether a quote spans a cut, so it is not one passage of the page."""
    return _NORMALIZED_GAP_MARKER in normalize_for_quote(quote)


def quote_in_context(quote: str, normalized_context: str) -> bool:
    """
    Check whether a quote appears in text normalized with ``normalize_for_quote``.

    A quote with the gap marker never does: the marker is ours, not the page's.
    """
    norm_quote = normalize_for_quote(quote)

    if not norm_quote or _NORMALIZED_GAP_MARKER in norm_quote:
        return False

    return norm_quote in normalized_context


LEGAL_SUFFIXES: Final[tuple[str, ...]] = (
    "pty ltd",
    "pty. ltd.",
    "pty limited",
    "pvt ltd",
    "pvt. ltd.",
    "private limited",
    "co., ltd.",
    "co. ltd",
    "l.l.c.",
    "llc",
    "inc.",
    "inc",
    "incorporated",
    "ltd.",
    "ltd",
    "limited",
    "corp.",
    "corp",
    "corporation",
    "co.",
    "co",
    "l.l.p.",
    "llp",
    "lp",
    "plc",
    "gmbh",
    "ag",
    "s.a.",
    "s.a.s.",
    "sas",
    "sarl",
    "s.r.l.",
    "srl",
    "b.v.",
    "bv",
    "n.v.",
    "nv",
    "oy",
    "ab",
)

_SUFFIXES_LONGEST_FIRST: Final[tuple[str, ...]] = tuple(
    sorted(LEGAL_SUFFIXES, key=len, reverse=True)
)
_NAME_TRIM: Final[str] = " ,.-"
_MIN_NAME_CHARS: Final[int] = 2


def _without_one_suffix(name: str) -> str | None:
    for suffix in _SUFFIXES_LONGEST_FIRST:
        cut = len(name) - len(suffix)
        # Whole words only: a separator must come before the suffix.
        if cut > 0 and name[cut:].lower() == suffix and name[cut - 1] in " ,":
            return name[:cut].strip(_NAME_TRIM)
    return None


def strip_legal_suffix(name: str) -> str:
    """
    Remove trailing legal-form words ("LLC", "Pty Ltd", "GmbH") from a name.

    Strips repeatedly, longest suffix first, whole words only and ignoring case.
    Never strips "Company", "Group" or "Holdings". Gives back the trimmed
    original when nothing would be left of the name.
    """
    original = name.strip()
    current = original
    while (stripped := _without_one_suffix(current)) is not None:
        current = stripped
    if len(current) < _MIN_NAME_CHARS:
        return original
    return current


def sha256_hex(text: str) -> str:
    """Return the lowercase SHA-256 hex digest of a string."""

    return hashlib.sha256(text.encode("utf-8")).hexdigest()
