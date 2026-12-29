"""Offline regression coverage for link, image and readable content quality."""
import sys
from types import SimpleNamespace

import pytest

from crawlrx import _utils_html as html
from crawlrx import _utils_readable as reader


BASE = "https://example.com/docs/page"


@pytest.mark.parametrize("raw", ["", "  ", "#part", "JAVASCRIPT:alert(1)",
    "data:image/png;base64,AA", "mailto:user@example.com", "https://[broken/",
    "https://example.com:bad/x", "http:///", "https://example.com:70000/x"])
def test_bad_link_does_not_abort_neighbor_extraction(raw):
    source = f'<a href="{raw}">Bad</a><a href="/good">Good</a>'
    assert html.extract_links(source, BASE) == ["https://example.com/good"]


def test_fragments_deduplicate_and_sort_before_link_limit():
    source = '<a href="/z#one">Z</a><a href="/a#one">A</a><a href="/a#two">A</a>'
    assert html.extract_links(source, BASE) == ["https://example.com/a", "https://example.com/z"]
    assert html.extract_links(source, BASE, max_count=1) == ["https://example.com/a"]


@pytest.mark.parametrize("extractor", [html.extract_links, html.extract_images])
@pytest.mark.parametrize("limit", [0, -1])
def test_nonpositive_limit_skips_parsing(monkeypatch, extractor, limit):
    def unexpected_parse(*args, **kwargs):
        raise AssertionError("zero results should not require an HTML parse")
    monkeypatch.setattr(html, "BeautifulSoup", unexpected_parse)
    assert extractor("<p>Content</p>", BASE, max_count=limit) == []


def test_document_base_resolves_links_images_and_markdown():
    source = '<base href="/assets/"><main><a href="guide">Guide</a><img src="image.png"></main>'
    assert html.extract_links(source, BASE) == ["https://example.com/assets/guide"]
    assert html.extract_images(source, BASE) == ["https://example.com/assets/image.png"]
    assert "https://example.com/assets/guide" in html.html_to_markdown(source, BASE)


@pytest.mark.parametrize("base", ["https://[", "javascript:bad", "data:text/plain,bad"])
def test_invalid_document_base_falls_back(base):
    source = f'<base href="{base}"><a href="next">Next</a><img src="photo.png">'
    assert html.extract_links(source, BASE) == ["https://example.com/docs/next"]
    assert html.extract_images(source, BASE) == ["https://example.com/docs/photo.png"]


def test_external_document_base_does_not_redefine_same_domain():
    source = '<base href="https://cdn.example.net/"><a href="file">CDN</a><a href="https://example.com/local">Local</a>'
    assert html.extract_links(source, BASE, same_domain=True) == ["https://example.com/local"]


def test_first_document_base_wins():
    source = '<base href="/first/"><base href="/second/"><a href="next">Next</a>'
    assert html.extract_links(source, BASE) == ["https://example.com/first/next"]


def test_responsive_and_lazy_images_include_picture_sources_only():
    source = '''<picture><source srcset="small.webp 400w, large.webp 1200w">
      <img src="fallback.jpg" data-src="lazy.jpg" data-original="original.jpg"
        data-lazy-src="later.jpg" srcset="retina.jpg 2x, fallback.jpg 1x"
        data-srcset="extra.jpg 2x" data-lazy-srcset="last.jpg 2x"></picture>
      <video><source src="video.mp4" srcset="not-image.jpg 1x"></video>'''
    names = ("small.webp", "large.webp", "fallback.jpg", "lazy.jpg", "original.jpg",
             "later.jpg", "retina.jpg", "extra.jpg", "last.jpg")
    expected = sorted("https://example.com/docs/" + name for name in names)
    assert html.extract_images(source, BASE) == expected
    assert html.extract_images(source, BASE, max_count=2) == expected[:2]


def test_srcset_data_uris_and_commas_inside_real_urls():
    source = '''<img srcset="data:image/png;base64,AA 1x, /image,name.jpg 2x,
      /final.png 3x" src="https://[bad/">'''
    assert html.extract_images(source, BASE) == ["https://example.com/final.png",
                                               "https://example.com/image,name.jpg"]


def test_image_fragments_are_preserved():
    assert html.extract_images('<img src="icons.svg#logo">', BASE) == [
        "https://example.com/docs/icons.svg#logo"]


def test_image_collection_uses_one_tree_scan(monkeypatch):
    soup = html.BeautifulSoup('<img src="one.jpg" data-src="two.jpg">', "html.parser")
    find_all = soup.find_all
    calls = []
    def recorded(*args, **kwargs):
        calls.append(args)
        return find_all(*args, **kwargs)
    monkeypatch.setattr(soup, "find_all", recorded)
    assert len(html._collect_images_from_soup(soup, BASE)) == 2
    assert len(calls) == 1


def test_noise_cleanup_preserves_content_names_and_article_heading():
    source = '''<nav>Navigation</nav><article><header><h1>Story title</h1></header>
      <p class="downloads">Download details</p><p class="shadow">Shadows explained</p>
      <p class="shareholder">Shareholder report</p><aside>Related items</aside>
      <div class="ad"><nav>Nested noise</nav></div><p hidden>Hidden</p>
      <p aria-hidden="true">Hidden too</p><header hidden>Hidden heading</header>
      <!-- Actual comment --></article>'''
    soup = html.strip_noise_elements(html.BeautifulSoup(source, "html.parser"))
    assert soup.get_text(" ", strip=True) == "Story title Download details Shadows explained Shareholder report"
    assert "Actual comment" not in str(soup)


def test_cleanup_uses_one_selector_pass(monkeypatch):
    soup = html.BeautifulSoup("<main><p>Story</p></main>", "html.parser")
    select = soup.select
    calls = []
    def recorded(selector):
        calls.append(selector)
        return select(selector)
    monkeypatch.setattr(soup, "select", recorded)
    html.strip_noise_elements(soup)
    assert len(calls) == 1


@pytest.fixture
def no_readability(monkeypatch):
    monkeypatch.setattr(reader, "_readable_via_readability", lambda *_args: False)


def test_readable_fragment_populates_html_without_head_text(no_readability):
    source = '<title>Page title</title><p>Body &amp; content</p><script>noise()</script>'
    result = reader.extract_readable_content(source)
    assert result["title"] == "Page title"
    assert result["text"] == "Body & content"
    assert "<p>Body &amp; content</p>" in result["html"]
    assert "noise" not in result["html"]
    assert result["word_count"] == 3


@pytest.mark.parametrize("summary", ["", "<div> </div>", "<script>noise()</script>"])
def test_empty_readability_result_falls_back_transactionally(monkeypatch, summary):
    document = SimpleNamespace(summary=lambda: summary, title=lambda: "Unusable title")
    monkeypatch.setitem(sys.modules, "readability", SimpleNamespace(Document=lambda _: document))
    result = reader.extract_readable_content('<title>Real title</title><article><p>Real article body</p></article>')
    assert result["title"] == "Real title"
    assert result["text"] == "Real article body"
    assert result["word_count"] == 3


def test_valid_readability_result_is_retained(monkeypatch):
    document = SimpleNamespace(summary=lambda: "<p>Readable article</p>", title=lambda: "Title")
    monkeypatch.setitem(sys.modules, "readability", SimpleNamespace(Document=lambda _: document))
    assert reader.extract_readable_content("<p>Original</p>") == {
        "title": "Title", "html": "<p>Readable article</p>", "text": "Readable article", "word_count": 2}


def test_dependency_free_fallback_decodes_entities_and_drops_code(no_readability, monkeypatch):
    monkeypatch.setattr(reader, "BS4_AVAILABLE", False)
    result = reader.extract_readable_content('''<head><title>Not body</title></head>
      <SCRIPT>hidden()</SCRIPT><style>.hidden{}</style><noscript>Unavailable</noscript>
      <!-- Comment --><p>Fish &amp; chips&nbsp;today</p>''')
    assert result["text"] == "Fish & chips today"
    assert result["word_count"] == 4


def test_empty_input_retains_empty_contract():
    assert reader.extract_readable_content("") == {"title": "", "text": "", "html": "", "word_count": 0}


def test_dependency_free_fallback_drops_unclosed_script(no_readability, monkeypatch):
    monkeypatch.setattr(reader, "BS4_AVAILABLE", False)
    result = reader.extract_readable_content("<p>Body content</p><script>unclosed_noise()")
    assert result["text"] == "Body content"
