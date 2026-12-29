"""Metadata extraction: title, description, OG tags, canonical, favicon."""
from __future__ import annotations

from typing import Any, Dict
from urllib.parse import urljoin

from ._utils_html import BS4_AVAILABLE, BeautifulSoup

METADATA_SELECTORS = {
    "title": 'meta[name="title"]',
    "description": 'meta[name="description"]',
    "og_title": 'meta[property="og:title"]',
    "og_description": 'meta[property="og:description"]',
    "og_image": 'meta[property="og:image"]',
    "og_url": 'meta[property="og:url"]',
    "canonical": 'link[rel="canonical"]',
    "favicon": 'link[rel="icon"], link[rel="shortcut icon"]',
    "author": 'meta[name="author"]',
}


_METADATA_INITIAL: Dict[str, Any] = {
    "title": None, "description": None, "og_title": None,
    "og_description": None, "og_image": None, "og_url": None,
    "canonical": None, "favicon": None, "author": None,
}
_METADATA_ABSOLUTISE_KEYS = ("canonical", "og_url", "og_image", "favicon")


def _resolve_link(base: str, value: str) -> str | None:
    try:
        return urljoin(base, value)
    except ValueError:
        return None


def _populate_metadata_meta_tags(metadata: Dict[str, Any], soup: "BeautifulSoup") -> None:
    """Keep the first nonempty value for each recognized field."""
    for element in soup.find_all(("meta", "link")):
        if element.name == "meta":
            name = str(element.get("name") or "").strip().lower()
            prop = str(element.get("property") or "").strip().lower()
            key = prop.replace("og:", "og_", 1) if prop.startswith("og:") else name
            if key in ("canonical", "favicon"):
                continue
            value = (element.get("content") or "").strip()
        else:
            rel = {token.lower() for token in element.get("rel", [])}
            key = "canonical" if "canonical" in rel else "favicon" if "icon" in rel else ""
            value = (element.get("href") or "").strip()
        if key in metadata and value and not metadata[key]:
            metadata[key] = value


def _backfill_title(metadata: Dict[str, Any], soup: "BeautifulSoup") -> None:
    """If meta tags didn't set title, fall back to ``<title>``."""
    if metadata["title"]:
        return
    title_tag = soup.find("title")
    if title_tag is not None:
        metadata["title"] = title_tag.get_text(strip=True)


def _absolutise_metadata_urls(metadata: Dict[str, Any], base_url: str) -> None:
    """Resolve canonical / og_url / og_image against ``base_url``."""
    for key in _METADATA_ABSOLUTISE_KEYS:
        value = metadata.get(key)
        if value:
            metadata[key] = _resolve_link(base_url, value)


def extract_metadata(html: str, base_url: str) -> Dict[str, Any]:
    """Extract page metadata (title, description, OG tags, canonical, favicon)."""
    if not BS4_AVAILABLE or not html:
        return {}
    from bs4 import SoupStrainer

    tags = SoupStrainer(["title", "meta", "link", "base"])
    soup = BeautifulSoup(html, "html.parser", parse_only=tags)
    metadata: Dict[str, Any] = dict(_METADATA_INITIAL)
    base = soup.find("base", href=True)
    if base:
        base_url = _resolve_link(base_url, base["href"]) or base_url
    _populate_metadata_meta_tags(metadata, soup)
    _backfill_title(metadata, soup)
    _absolutise_metadata_urls(metadata, base_url)
    return metadata
