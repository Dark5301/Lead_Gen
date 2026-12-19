"""
Turn a homepage's HTML into plain text and links (LG-016). Pure: no I/O.

Forgiving on purpose: real pages leave out </head>, forget to close <noscript>
or are cut off in the middle, and none of that may swallow the visible text.
"""

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Final
from urllib.parse import urldefrag, urljoin, urlsplit

from leadgen.utils.urls import url_key

MAX_LABEL_CHARS: Final[int] = 300

# Never text a visitor reads.
_SKIPPED: Final[frozenset[str]] = frozenset(
    {"script", "style", "noscript", "svg", "template"}
)
# html.parser itself ends these two; an unclosed one hides the rest, as it does
# in a browser. The others are read again as if they had not been opened.
_RAW_TEXT: Final[frozenset[str]] = frozenset({"script", "style"})
_HEAD_TAGS: Final[frozenset[str]] = frozenset(
    {"html", "head", "title", "meta", "link", "base", *_SKIPPED}
)
_BLOCKS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "body",
        "br",
        "button",
        "caption",
        "dd",
        "details",
        "dialog",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "legend",
        "li",
        "main",
        "menu",
        "nav",
        "ol",
        "option",
        "p",
        "pre",
        "section",
        "select",
        "summary",
        "table",
        "tbody",
        "tfoot",
        "thead",
        "tr",
        "ul",
    }
)
_CELLS: Final[frozenset[str]] = frozenset({"td", "th"})
_WHITESPACE_RE: Final = re.compile(r"\s+")
_INVISIBLE_RE: Final = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_MAX_REREADS: Final[int] = 5


@dataclass(frozen=True, slots=True)
class Link:
    url: str  # absolute http(s), without a fragment
    label: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class HtmlPage:
    title: str = field(repr=False)
    text: str = field(repr=False)  # one line per block, no empty lines
    links: tuple[Link, ...] = field(repr=False)


def _collapse(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", _INVISIBLE_RE.sub("", text)).strip()


class _Reader(HTMLParser):
    def __init__(self, unopened: frozenset[int]) -> None:
        super().__init__(convert_charrefs=True)
        self._unopened = unopened
        self._openings = 0
        # The skipped element being read: its tag, its number and nesting depth.
        self._skipping: str | None = None
        self.skipping_number = 0
        self._skip_depth = 0
        self._in_head = False
        self._in_title = False
        self._title: list[str] = []
        self._title_done = False
        self._text: list[str] = []
        self.base: str | None = None
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._label: list[str] = []
        self._fallbacks: list[str] = []

    @property
    def unclosed(self) -> bool:
        return self._skipping is not None and self._skipping not in _RAW_TEXT

    @property
    def title(self) -> str:
        return _collapse("".join(self._title))

    @property
    def text(self) -> str:
        lines = (_collapse(line) for line in "".join(self._text).split("\n"))
        return "\n".join(line for line in lines if line)

    def _end_link(self) -> None:
        if self._href is None:
            return
        label = _collapse("".join(self._label))
        if not label:
            label = next((f for f in map(_collapse, self._fallbacks) if f), "")
        self.links.append((self._href, label[:MAX_LABEL_CHARS].strip()))
        self._href = None
        self._label = []
        self._fallbacks = []

    def _start_link(self, attributes: dict[str, str | None]) -> None:
        self._end_link()
        href = (attributes.get("href") or "").strip()
        if href:
            self._href = href
            self._fallbacks = [
                attributes.get("title") or "",
                attributes.get("aria-label") or "",
            ]

    def _skips(self, tag: str) -> bool:
        """True when this start tag belongs to something that is skipped."""
        if self._skipping is not None:
            if tag == self._skipping:
                self._skip_depth += 1
            return True
        if tag not in _SKIPPED:
            return False
        self._openings += 1
        if self._openings not in self._unopened:
            self._skipping = tag
            self.skipping_number = self._openings
            self._skip_depth = 1
        return True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body" and self._skipping not in _RAW_TEXT:
            self._skipping = None
        if self._skips(tag):
            return
        if tag == "head":
            self._in_head = True
        elif tag not in _HEAD_TAGS:
            self._in_head = False
            self._in_title = False
        attributes = dict(attrs)
        if tag == "title":
            self._in_title = not self._title_done
        elif tag == "base" and self.base is None:
            self.base = attributes.get("href")
        elif tag == "a":
            self._start_link(attributes)
        elif tag == "img" and self._href is not None:
            self._fallbacks.append(attributes.get("alt") or "")
        self._break(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # "<svg/>" is complete; "<div/>" is a start tag, as browsers read it.
        if tag in _SKIPPED:
            return
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if self._skipping is not None:
            if tag == self._skipping:
                self._skip_depth -= 1
                if self._skip_depth == 0:
                    self._skipping = None
            return
        if tag == "head":
            self._in_head = False
        elif tag == "title" and self._in_title:
            self._in_title = False
            self._title_done = True
        elif tag == "a":
            self._end_link()
        self._break(tag)

    def _break(self, tag: str) -> None:
        mark = "\n" if tag in _BLOCKS else " " if tag in _CELLS else ""
        if mark:
            self._text.append(mark)
            self._label.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skipping is not None:
            return
        if self._in_title:
            self._title.append(data)
        elif not self._in_head:
            # A line break in the source is only a space on the page.
            self._text.append(_WHITESPACE_RE.sub(" ", data))
            if self._href is not None:
                self._label.append(data)

    def finish(self) -> None:
        self.close()
        self._end_link()


def _read(html: str) -> _Reader:
    unopened: frozenset[int] = frozenset()
    for _ in range(_MAX_REREADS):
        reader = _Reader(unopened)
        reader.feed(html)
        reader.finish()
        if not reader.unclosed:
            break
        unopened |= {reader.skipping_number}
    return reader


def _is_web(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def _resolve(base: str, href: str) -> str | None:
    """The absolute web URL of a link, or None when it is not a page."""
    if href.startswith("#"):
        return None
    try:
        url = urldefrag(urljoin(base, href)).url
    except ValueError:
        return None
    return url if _is_web(url) else None


def _links(reader: _Reader, page_url: str) -> tuple[Link, ...]:
    base = page_url
    if reader.base:
        base = _resolve(page_url, reader.base.strip()) or page_url
    found: dict[str, Link] = {}
    for href, label in reader.links:
        url = _resolve(base, href)
        if url is None:
            continue
        key = url_key(url)
        known = found.get(key)
        if known is None:
            found[key] = Link(url, label)
        elif label and not known.label:
            # A logo or icon often links first; the text link names the page.
            found[key] = Link(known.url, label)
    return tuple(found.values())


def read_html(html: str, page_url: str) -> HtmlPage:
    """The visible text, title and links of one page served from ``page_url``."""
    reader = _read(html)
    return HtmlPage(
        title=reader.title, text=reader.text, links=_links(reader, page_url)
    )


__all__ = ["MAX_LABEL_CHARS", "HtmlPage", "Link", "read_html"]
