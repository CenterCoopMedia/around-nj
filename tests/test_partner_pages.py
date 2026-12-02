"""Partner page dates come from the page, and refused sites stay untouched."""

import http.server
import json
import socket
import sys
import threading

import build_around_nj_demo as build
import pytest
import scrape_partner_homepages as scrape

ARTICLE = """<html><head><meta property="og:title" content="Board votes">
<script type="application/ld+json">{"datePublished": "2026-12-01T16:00:00Z"}</script>
</head></html>"""


def parsed(text: str) -> scrape.PageParser:
    page = scrape.PageParser()
    page.feed(text)
    return page


def test_body_with_connection_close_is_read_in_full(monkeypatch):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "7")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"<rss/>\n")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = server.server_address
    monkeypatch.setattr(
        build,
        "pinned_addrinfo",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 0, address)],
    )
    try:
        url = f"http://feed.example:{address[1]}/"
        assert build.fetch_url_bytes(url) == (200, b"<rss/>\n")
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "text,expected",
    [
        (ARTICLE, "2026-12-01T16:00:00Z"),
        (
            '<meta itemprop="datePublished" content="2026-11-26T05:00:00-05:00">',
            "2026-11-26T05:00:00-05:00",
        ),
        ("<p>December 1, 2026</p>", None),
        ('<meta property="article:published_time" content="soon">', None),
    ],
)
def test_page_published(text, expected):
    assert scrape.page_published(parsed(text)) == expected


def test_article_links_stay_on_the_site_and_path():
    page = parsed(
        '<a href="/p/one?x=1">a</a><a href="/p/one">b</a><a href="/about">c</a>'
        '<a href="https://other.example/p/two">d</a>'
    )
    links = scrape.article_links(page, "https://news.example.org/", "/p/")
    assert links == ["https://news.example.org/p/one"]


def run_scraper(monkeypatch, tmp_path, homes):
    partners = [{"org": url, "scrape": url} for url in homes]
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "pbs_partners.json").write_text(json.dumps(partners))
    monkeypatch.setattr(scrape, "ROOT", tmp_path)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test")
    monkeypatch.setattr(scrape, "scrape_home", lambda url, schema: homes[url])
    monkeypatch.setattr(scrape.PageReader, "read", lambda self, url: parsed(ARTICLE))
    monkeypatch.setattr(sys, "argv", ["scrape", "--output", str(tmp_path / "o.json")])
    scrape.main()
    return json.loads((tmp_path / "o.json").read_text())["results"]


def test_credit_run_out_skips_the_remaining_sites(monkeypatch, tmp_path):
    out = {"ok": False, "stories": [], "error": scrape.NO_CREDITS}
    good = {
        "ok": True,
        "stories": [{"title": "T", "url": "https://a.example.org/1"}],
        "error": None,
    }
    mark = tmp_path / "logs" / "firecrawl-credits-out"
    results = run_scraper(
        monkeypatch,
        tmp_path,
        {"https://a.example.org": out, "https://b.example.org": good},
    )
    assert mark.exists()
    notified = tmp_path / "logs" / "firecrawl-credits-out.notified"
    notified.touch()
    assert [block["error"] for block in results] == [scrape.NO_CREDITS] * 2
    results = run_scraper(monkeypatch, tmp_path, {"https://a.example.org": good})
    assert not mark.exists() and not notified.exists()
    assert results[0]["stories"][0]["published"] == "2026-12-01T16:00:00Z"


def test_one_bad_page_date_does_not_stop_the_run(monkeypatch):
    bad = '<meta itemprop="datePublished" content="0001-01-01T00:00:00+05:00">'
    pages = {"https://a.example.org/1": bad, "https://a.example.org/2": ARTICLE}
    monkeypatch.setattr(scrape.PageReader, "read", lambda self, url: parsed(pages[url]))
    stories = [{"title": "T", "url": url} for url in pages]
    kept, undated, unread = scrape.date_stories(stories, scrape.PageReader())
    assert [story["url"] for story in kept] == ["https://a.example.org/2"]
    assert (undated, unread) == (0, 1)


@pytest.mark.parametrize("refused", [True, False])
def test_firecrawl_is_not_used_when_the_site_refuses_us(monkeypatch, tmp_path, refused):
    def refuse(self, url):
        raise scrape.Refused("http 403") if refused else ValueError("http 503")

    partner = [{"org": "A", "scrape": "https://a.example.org"}]
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "pbs_partners.json").write_text(json.dumps(partner))
    monkeypatch.setattr(scrape, "ROOT", tmp_path)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test")
    monkeypatch.setattr(scrape, "scrape_home", lambda *_: pytest.fail("called"))
    monkeypatch.setattr(scrape.PageReader, "read", refuse)
    monkeypatch.setattr(sys, "argv", ["scrape", "--output", str(tmp_path / "o.json")])
    if refused:
        scrape.main()
    else:
        with pytest.raises(SystemExit, match="every Firecrawl scrape failed"):
            scrape.main()
    result = json.loads((tmp_path / "o.json").read_text())["results"][0]
    assert (result["error"] == scrape.REFUSED) is refused
