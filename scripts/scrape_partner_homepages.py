#!/usr/bin/env python3
"""Collect recent headlines from partner homepages that have no usable RSS.

A plain fetch reads each "scrape" homepage and keeps links whose path contains
the row's "article_path". The date comes from the article page itself; an item
whose page gives no date is left out.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_around_nj_demo import (  # noqa: E402
    UA,
    fetch_url_bytes,
    parse_published_text,
    valid_story_link,
)

MAX_ARTICLES = 15
PAUSE_SECONDS = 1.0
JSON_LD_DATE = re.compile(r'"datePublished"\s*:\s*"([^"]+)"')


class Refused(ValueError):
    """The site declines automated access, as opposed to being unreachable."""


class PageParser(HTMLParser):
    """Collect links, meta values and JSON-LD text from one page."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []
        self.meta: dict[str, str] = {}
        self.json_ld = ""
        self._in_json_ld = False

    def handle_starttag(self, tag, attrs) -> None:
        values = {key: value or "" for key, value in attrs}
        if tag == "a" and values.get("href"):
            self.links.append(values["href"])
        elif tag == "meta":
            key = values.get("property") or values.get("itemprop") or ""
            if key and values.get("content"):
                self.meta.setdefault(key, values["content"])
        elif tag == "script":
            self._in_json_ld = values.get("type") == "application/ld+json"

    def handle_endtag(self, tag) -> None:
        if tag == "script":
            self._in_json_ld = False

    def handle_data(self, data) -> None:
        if self._in_json_ld:
            self.json_ld += data


class PageReader:
    """Plain fetches that follow robots.txt and pause between requests."""

    def __init__(self) -> None:
        self.robots: dict[str, RobotFileParser | None] = {}

    def check(self, url: str) -> None:
        """Raise unless the host's robots.txt allows this URL."""
        parts = urlparse(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self.robots:
            rules: RobotFileParser | None = RobotFileParser()
            try:
                status, body = fetch_url_bytes(origin + "/robots.txt")
            except Exception:
                status, body = 0, b""
            if status == 200:
                rules.parse(body.decode("utf-8", "replace").splitlines())
            elif 400 <= status < 500 and status not in (401, 403, 429):
                rules.parse([])
            else:
                rules = None
            self.robots[origin] = rules
        rules = self.robots[origin]
        if rules is None:
            raise ValueError("robots.txt unavailable")
        if not rules.can_fetch(UA, url):
            raise Refused("robots.txt refuses")

    def read(self, url: str) -> PageParser:
        time.sleep(PAUSE_SECONDS)
        status, body = fetch_url_bytes(url, check=self.check)
        if status in (401, 402, 403, 451):
            raise Refused(f"http {status}")
        if status != 200:
            raise ValueError(f"http {status}")
        page = PageParser()
        page.feed(body.decode("utf-8", "replace"))
        return page


def page_published(page: PageParser) -> str | None:
    """Return the article page's own publication date, or None."""
    match = JSON_LD_DATE.search(page.json_ld)
    for raw in (
        page.meta.get("article:published_time"),
        page.meta.get("datePublished"),
        match.group(1) if match else None,
    ):
        if raw and parse_published_text(raw) is not None:
            return raw
    return None


def article_links(page: PageParser, home: str, article_path: str) -> list[str]:
    host = urlparse(home).netloc
    found: list[str] = []
    for href in page.links:
        link = urljoin(home, href).split("#")[0].split("?")[0]
        if urlparse(link).netloc != host or article_path not in urlparse(link).path:
            continue
        if valid_story_link(link) and link not in found:
            found.append(link)
    return found


def date_stories(
    stories: list[dict], reader: PageReader
) -> tuple[list[dict], int, int]:
    """Keep stories with a date on the article page; count undated and unread."""
    kept = []
    unread = 0
    for story in stories[:MAX_ARTICLES]:
        try:
            page = reader.read(story["url"])
            published = page_published(page)
        except Exception as exc:
            unread += 1
            print(f"    unread: {story['url']} ({exc})"[:200], flush=True)
            continue
        title = story["title"] or page.meta.get("og:title", "").strip()
        if published and title:
            kept.append({"title": title, "url": story["url"], "published": published})
    tried = len(stories[:MAX_ARTICLES])
    return kept, tried - len(kept) - unread, unread


def read_home(url: str, article_path: str, reader: PageReader) -> dict:
    try:
        links = article_links(reader.read(url), url, article_path)
    except Exception as exc:
        return {"ok": False, "stories": [], "error": str(exc)[:160]}
    stories = [{"title": "", "url": link} for link in links]
    return {"ok": True, "stories": stories, "error": None}


def write_results(out: Path, results: list[dict]) -> None:
    """Write after each partner, so a timeout keeps the completed ones."""
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "results": results,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(out)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output",
        default=str(ROOT / "drafts" / "scraped_headlines.json"),
    )
    parser.add_argument(
        "--limit", type=int, default=0, help="Scrape at most N sites (0=all)"
    )
    args = parser.parse_args()

    partners = json.loads(
        (ROOT / "config" / "pbs_partners.json").read_text(encoding="utf-8")
    )
    targets = []
    for partner in partners:
        if partner.get("snapshot") is False:
            continue
        scrape = partner.get("scrape")
        if not scrape:
            continue
        targets.append(partner)
    if args.limit:
        targets = targets[: args.limit]

    out = Path(args.output)
    results = []
    reader = PageReader()
    for partner in targets:
        url = partner["scrape"]
        print(f"scrape {partner['org']}: {url}", flush=True)
        hit = read_home(url, partner["article_path"], reader)
        found = min(len(hit["stories"]), MAX_ARTICLES)
        hit["stories"], undated, unread = date_stories(hit["stories"], reader)
        if undated or unread:
            print(f"  left out {undated} undated and {unread} unread articles")
        # Failures are log lines only. This job sends no notices.
        if found and unread == found:
            hit = {"ok": False, "stories": [], "error": "no article page was readable"}
        results.append(
            {
                "org": partner["org"],
                "url": url,
                "ok": hit["ok"],
                "error": hit["error"],
                "stories": [
                    {**story, "source": partner["org"], "partner": True}
                    for story in hit["stories"]
                ],
            }
        )
        print(
            f"  {'ok' if hit['ok'] else 'fail'} {len(hit['stories'])} stories"
            + (f" ({hit['error']})" if hit["error"] else ""),
            flush=True,
        )
        write_results(out, results)

    print(f"wrote {out}")
    if targets and not any(block["ok"] for block in results):
        raise SystemExit("every configured scrape failed")


if __name__ == "__main__":
    main()
