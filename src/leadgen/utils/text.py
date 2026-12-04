import hashlib
import re
import unicodedata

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


def quote_in_context(quote: str, normalized_context: str) -> bool:
    """Check whether a quote appears in already-normalized text."""
    norm_quote = normalize_for_match(quote)

    if not norm_quote:
        return False

    return norm_quote in normalized_context


def sha256_hex(text: str) -> str:
    """Return the lowercase SHA-256 hex digest of a string."""

    return hashlib.sha256(text.encode("utf-8")).hexdigest()
