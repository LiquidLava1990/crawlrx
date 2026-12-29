"""HTML utilities: cleanup, links/images, markdown conversion, readability.

BeautifulSoup-driven: every function falls back gracefully when ``bs4``
is unavailable. Splits cleanly between the static helpers (cleanup,
link/image extraction) and the conversion pipelines (markdown, readable).
"""
from __future__ import annotations

import logging
import re
from heapq import nsmallest
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urldefrag, urljoin, urlparse

from ._scraper_helpers import PARSE_EXCEPTIONS

# ---------------------------------------------------------------------------
# Optional deps -- BS4, markdownify, html2text
# ---------------------------------------------------------------------------

try:
    from bs4 import BeautifulSoup, Comment, Tag
    BS4_AVAILABLE = True
except ImportError:
    BS4_AVAILABLE = False
    BeautifulSoup = None  # type: ignore[assignment, misc]  because bs4 is optional; None sentinel gates BS4_AVAILABLE callers
    Tag = None  # type: ignore[assignment, misc]  because bs4 is optional; None sentinel gates BS4_AVAILABLE callers

try:
    from markdownify import markdownify as md
    MARKDOWNIFY_AVAILABLE = True
except ImportError:
    MARKDOWNIFY_AVAILABLE = False

try:
    import html2text
    HTML2TEXT_AVAILABLE = True
except ImportError:
    HTML2TEXT_AVAILABLE = False


_BS4_PARSE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    AttributeError, TypeError, ValueError, KeyError, IndexError, LookupError,
)
_HTML_CONVERT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    AttributeError, TypeError, ValueError, KeyError, RuntimeError, OSError,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Text cleaning
# ---------------------------------------------------------------------------


def clean_text(text: str) -> str:
    """Collapse whitespace, strip empty lines, trim outer whitespace."""
    if not text:
        return ""
    return " ".join(text.split())


def count_words(text: str) -> int:
    """Count whitespace-separated words in ``text``."""
    if not text:
        return 0
    return len(text.split())


def truncate_text(text: str, max_length: int = 500) -> str:
    """Truncate ``text`` to ``max_length`` with an ellipsis at a word boundary."""
    if len(text) <= max_length:
        return text
    return text[:max_length].rsplit(' ', 1)[0] + "..."


# ---------------------------------------------------------------------------
# Noise stripping + link absolutising
# ---------------------------------------------------------------------------

STRIP_SELECTORS = [
    "nav", "header", "footer", "aside", ".nav", ".navbar", ".navigation",
    ".site-header", ".site-footer", ".sidebar", ".cookie", ".cookie-banner",
    ".popup", "#nav", "#header", "#footer", "#sidebar",
    "script", "style", "noscript", "iframe", "object", "embed",
    ".advertisement", ".ad", ".ads", ".ad-banner",
    ".social", ".share", ".newsletter", "[hidden]", "[aria-hidden='true']",
]


def strip_noise_elements(soup: "BeautifulSoup") -> "BeautifulSoup":
    """Remove navigation, ads, cookies, scripts, and other noise from ``soup``."""
    if not BS4_AVAILABLE:
        return soup

    try:
        for element in soup.select(",".join(STRIP_SELECTORS)):
            if element.name is None:
                continue
            if (element.name in ("header", "footer")
                    and element.find_parent(["article", "main"])
                    and not element.has_attr("hidden")
                    and element.get("aria-hidden") != "true"):
                continue
            element.decompose()
    except _BS4_PARSE_EXCEPTIONS as exc:
        logger.debug("Suppressed error: %s", exc)

    for comment in soup.find_all(
        string=lambda text: isinstance(text, Comment)
    ):
        comment.extract()

    return soup


def _absolutise_links(soup: "BeautifulSoup", base_url: str) -> None:
    """Rewrite href/src on a soup tree to absolute URLs (in place)."""
    if not base_url:
        return
    for tag in soup.find_all(["a", "img"]):
        if tag.get("href"):
            tag["href"] = urljoin(base_url, tag["href"])
        if tag.get("src"):
            tag["src"] = urljoin(base_url, tag["src"])


# ---------------------------------------------------------------------------
# HTML -> Markdown pipeline
# ---------------------------------------------------------------------------


def _try_markdownify(html_clean: str) -> Optional[str]:
    """Convert via markdownify; None if unavailable or failure."""
    if not MARKDOWNIFY_AVAILABLE:
        return None
    try:
        markdown = md(
            html_clean,
            heading_style="ATX",
            bullets="-",
            strip=["script", "style", "nav", "header", "footer", "aside"],
        )
        return markdown.strip("\r\n")
    except _HTML_CONVERT_EXCEPTIONS as exc:
        logger.warning("markdownify failed: %s", exc)
        return None


def _try_html2text(html_clean: str) -> Optional[str]:
    """Convert via html2text; None if unavailable or failure."""
    if not HTML2TEXT_AVAILABLE:
        return None
    try:
        converter = html2text.HTML2Text()
        converter.ignore_links = False
        converter.ignore_images = True
        converter.ignore_tables = False
        converter.body_width = 0
        converter.wrap_links = False
        return converter.handle(html_clean).strip("\r\n")
    except _HTML_CONVERT_EXCEPTIONS as exc:
        logger.warning("html2text failed: %s", exc)
        return None


def _prepare_markdown_soup(html: str, base_url: str) -> "BeautifulSoup":
    """Parse, denoise, narrow to main content, absolutise links."""
    soup = BeautifulSoup(html, "html.parser")
    base_url = _document_base(soup, base_url)
    soup = strip_noise_elements(soup)
    main_content = (
        soup.find("main")
        or soup.find("article")
        or soup.find("div", class_="content")
    )
    if main_content:
        soup = BeautifulSoup(str(main_content), "html.parser")
    _absolutise_links(soup, base_url)
    return soup


def html_to_markdown(html: str, base_url: str = "") -> str:
    """Convert HTML to clean Markdown (markdownify > html2text > BS4 fallback)."""
    if not html:
        return ""
    if not BS4_AVAILABLE:
        return re.sub(r"<[^>]+>", "", html)
    soup = _prepare_markdown_soup(html, base_url)
    html_clean = str(soup)
    via_md = _try_markdownify(html_clean)
    if via_md is not None:
        return via_md
    via_h2t = _try_html2text(html_clean)
    if via_h2t is not None:
        return via_h2t
    return _bs4_to_markdown(soup)


# ---------------------------------------------------------------------------
# BS4 -> markdown fallback formatters
# ---------------------------------------------------------------------------

_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_BLOCK_PARENT_TAGS = ("p", "li", "h1", "h2", "h3", "h4", "h5", "h6")


def _format_heading(elem: "Tag", text: str) -> List[str]:
    level = int(elem.name[1])
    return [f"{'#' * level} {text}"]


def _format_blockquote(_: "Tag", text: str) -> List[str]:
    return [f"> {line}" for line in text.split("\n")]


def _format_paragraph(_: "Tag", text: str) -> List[str]:
    return [text]


def _format_listitem(_: "Tag", text: str) -> List[str]:
    return [f"- {text}"]


def _format_pre(elem: "Tag", _: str) -> List[str]:
    return [f"```\n{elem.get_text()}\n```"]


def _format_anchor(elem: "Tag", text: str) -> Optional[List[str]]:
    href = elem.get("href")
    if not href:
        return None
    return [f"[{text}]({href})"]


def _format_loose_text(elem: "Tag", text: str) -> Optional[List[str]]:
    parent = elem.parent
    if parent is None or parent.name in _BLOCK_PARENT_TAGS or len(text) <= 20:
        return None
    return [text]


_BS4_TAG_FORMATTERS: Dict[str, Callable[..., List[str]]] = {
    "p": _format_paragraph,
    "li": _format_listitem,
    "pre": _format_pre,
    "blockquote": _format_blockquote,
}


def _format_bs4_tag(elem: "Tag", text: str) -> List[str]:
    """Render one BS4 Tag to markdown lines (returns 0..N lines)."""
    name = elem.name
    if name in _HEADING_TAGS:
        return _format_heading(elem, text)
    direct = _BS4_TAG_FORMATTERS.get(name)
    if direct is not None:
        return direct(elem, text)
    if name == "a":
        anchor = _format_anchor(elem, text)
        if anchor is not None:
            return anchor
    loose = _format_loose_text(elem, text)
    return loose if loose is not None else []


def _bs4_to_markdown(soup: "BeautifulSoup") -> str:
    """Fallback: convert BeautifulSoup to markdown-like text."""
    lines: List[str] = []
    for elem in soup.descendants:
        if not isinstance(elem, Tag):
            continue
        text = elem.get_text(strip=True)
        if not text:
            continue
        lines.extend(_format_bs4_tag(elem, text))
    return "\n\n".join(lines)


# ---------------------------------------------------------------------------
# Link + image extraction
# ---------------------------------------------------------------------------


def _normalize_link(href: str, base_url: str) -> Optional[str]:
    """Resolve ``href`` against ``base_url`` and filter unsupported schemes."""
    if not isinstance(href, str):
        return None
    href = href.strip()
    if not href or href.startswith("#"):
        return None
    try:
        full_url = urljoin(base_url, href)
        parsed = urlparse(full_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        if parsed.port is not None and not 0 < parsed.port <= 65535:
            return None
        return full_url
    except (ValueError, TypeError):
        return None


def _document_base(soup: "BeautifulSoup", base_url: str) -> str:
    """Honor the first document base when it resolves to an HTTP(S) URL."""
    base = soup.find("base", href=True)
    return (_normalize_link(base.get("href"), base_url) if base else None) or base_url


def extract_links(
    html: str,
    base_url: str,
    same_domain: bool = False,
    max_count: int = 500,
) -> List[str]:
    """Extract unique absolute links (optionally same-domain only)."""
    if not BS4_AVAILABLE or not html or max_count <= 0:
        return []

    soup = BeautifulSoup(html, 'html.parser')
    document_base = _document_base(soup, base_url)
    links: set[str] = set()
    try:
        base_domain = urlparse(base_url).netloc.lower() if base_url else ""
    except ValueError:
        base_domain = ""

    for a_tag in soup.find_all('a', href=True):
        candidate = _normalize_link(a_tag['href'], document_base)
        if candidate is None:
            continue
        candidate = urldefrag(candidate)[0]
        if same_domain and urlparse(candidate).netloc.lower() != base_domain:
            continue
        links.add(candidate)

    return nsmallest(max_count, links)


def _normalize_image(raw: str, base_url: str) -> Optional[str]:
    """Resolve image src/data-src against ``base_url``, drop ``data:`` URIs."""
    return _normalize_link(raw, base_url)


def _srcset_urls(value: str) -> List[str]:
    """Read srcset URL tokens without splitting commas inside URL payloads."""
    urls = []
    position = 0
    while position < len(value):
        while position < len(value) and (value[position].isspace() or value[position] == ","):
            position += 1
        start = position
        while position < len(value) and not value[position].isspace():
            position += 1
        token = value[start:position]
        if token:
            urls.append(token.rstrip(","))
        if token.endswith(","):
            continue
        while position < len(value) and value[position] != ",":
            position += 1
    return urls


def _collect_images_from_soup(soup: "BeautifulSoup", base_url: str) -> set[str]:
    """Walk soup for ``img[src]`` plus lazy-load attribute variants."""
    images: set[str] = set()
    for img in soup.find_all(["img", "source"]):
        if img.name == "source" and not img.find_parent("picture"):
            continue
        for attr in ('src', 'data-src', 'data-original', 'data-lazy-src'):
            raw = img.get(attr)
            if not raw:
                continue
            candidate = _normalize_image(raw, base_url)
            if candidate is not None:
                images.add(candidate)
        for attr in ("srcset", "data-srcset", "data-lazy-srcset"):
            for raw in _srcset_urls(img.get(attr, "")):
                candidate = _normalize_image(raw, base_url)
                if candidate is not None:
                    images.add(candidate)
    return images


def extract_images(html: str, base_url: str, max_count: int = 500) -> List[str]:
    """Extract unique absolute image URLs (lazy-load attributes included)."""
    if not BS4_AVAILABLE or not html or max_count <= 0:
        return []

    soup = BeautifulSoup(html, 'html.parser')
    images = _collect_images_from_soup(soup, _document_base(soup, base_url))
    return nsmallest(max_count, images)


# ---------------------------------------------------------------------------
# Title extraction
# ---------------------------------------------------------------------------


def extract_title(html: str) -> Optional[str]:
    """Extract page title from HTML (BS4 first, regex fallback)."""
    if not html:
        return None
    if BS4_AVAILABLE:
        try:
            soup = BeautifulSoup(html, "html.parser")
            tag = soup.find("title")
            return tag.get_text(strip=True) if tag else None
        except _BS4_PARSE_EXCEPTIONS as exc:
            logger.debug("Suppressed error: %s", exc)
    m = re.search(r"<title[^>]*>([^<]+)</title>", html, re.IGNORECASE)
    return m.group(1).strip() if m else None


# ---------------------------------------------------------------------------
# Structured data (JSON-LD, Open Graph, Schema.org)
# ---------------------------------------------------------------------------


def extract_structured_data(html: str) -> dict:
    """Extract JSON-LD, Open Graph, and Schema.org data from HTML."""
    import json
    result: dict = {"json_ld": [], "open_graph": {}, "schema_org": []}
    if not BS4_AVAILABLE:
        return result

    soup = BeautifulSoup(html, "html.parser")

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
            result["json_ld"].append(data)
        except PARSE_EXCEPTIONS as exc:
            logger.debug("JSON-LD parse error: %s", exc)

    open_graph: dict = result["open_graph"]
    for meta in soup.find_all("meta", property=lambda x: x and x.startswith("og:")):
        key = meta.get("property", "").replace("og:", "")
        open_graph[key] = meta.get("content", "")

    return result


# Readability extraction lives in ``_utils_readable`` to keep this file
# under the 500 LOC ceiling.
from ._utils_readable import extract_readable_content  # noqa: E402, F401
