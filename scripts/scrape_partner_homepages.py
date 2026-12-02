#!/usr/bin/env python3
"""Collect recent headlines from partner homepages that have no usable RSS.

A row with "article_path" is read by plain fetch. Other rows use Firecrawl to
find the links. Either way the date comes from the article page itself; an item
whose page gives no date is left out.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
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

PASS_GET = Path.home() / ".claude" / "pass-get"
FIRECRAWL_PASS = "claude/api/firecrawl"
TIMEOUT_SECONDS = 120
MAX_ARTICLES = 15
PAUSE_SECONDS = 1.0
NO_CREDITS = "no firecrawl credits"
REFUSED = "site refuses our fetch"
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

    def allowed(self, url: str) -> bool:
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
        return rules.can_fetch(UA, url)

    def read(self, url: str) -> PageParser:
        if not self.allowed(url):
            raise Refused("robots.txt refuses")
        time.sleep(PAUSE_SECONDS)
        status, body = fetch_url_bytes(url)
        if status in (401, 402, 403, 451):
            raise Refused(f"http {status}")
        if status != 200:
            raise ValueError(f"http {status}")
        page = PageParser()
        page.feed(body.decode("utf-8", "replace"))
        return page

    def refusal(self, url: str) -> str | None:
        """Why Firecrawl must not fetch this homepage, or None if it may."""
        try:
            self.read(url)
        except Refused as exc:
            print(f"  not sent to Firecrawl: {exc}", flush=True)
            return REFUSED
        except Exception as exc:
            return f"homepage unreachable: {exc}"[:160]
        return None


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
    return kept, len(stories) - len(kept) - unread, unread


def read_home(url: str, article_path: str, reader: PageReader) -> dict:
    try:
        links = article_links(reader.read(url), url, article_path)
    except Exception as exc:
        return {"ok": False, "stories": [], "error": str(exc)[:160]}
    stories = [{"title": "", "url": link} for link in links]
    return {"ok": True, "stories": stories, "error": None}


def load_api_key() -> None:
    if os.environ.get("FIRECRAWL_API_KEY"):
        return
    if not PASS_GET.exists():
        return
    try:
        key = (
            subprocess.check_output(
                [str(PASS_GET), FIRECRAWL_PASS],
                timeout=8,
                stderr=subprocess.DEVNULL,
            )
            .decode()
            .strip()
        )
    except Exception:
        return
    if key:
        os.environ["FIRECRAWL_API_KEY"] = key


def parse_firecrawl_payload(data: object) -> list[dict]:
    if not isinstance(data, dict):
        return []
    nested = data.get("json") if isinstance(data.get("json"), dict) else {}
    stories = data.get("stories") or nested.get("stories") or []
    if not isinstance(stories, list):
        return []
    out = []
    for item in stories:
        if not isinstance(item, dict):
            continue
        title = " ".join(str(item.get("title") or "").split()).strip()
        url = valid_story_link(str(item.get("url") or "").strip())
        if not title or not url:
            continue
        out.append({"title": title, "url": url})
    return out


def scrape_home(url: str, schema: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="around-nj-fc-") as tmp:
        out = Path(tmp) / "out.json"
        cmd = [
            "firecrawl",
            "scrape",
            url,
            "--only-main-content",
            "--wait-for",
            "2500",
            "--format",
            "json",
            "--schema-file",
            str(schema),
            "-o",
            str(out),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=TIMEOUT_SECONDS,
                env=os.environ.copy(),
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "stories": [], "error": "timeout"}
        except OSError as exc:
            return {"ok": False, "stories": [], "error": type(exc).__name__}
        if proc.returncode != 0 or not out.exists():
            err = (proc.stderr or proc.stdout or "scrape failed").strip().splitlines()
            if any("insufficient credits" in line.lower() for line in err):
                return {"ok": False, "stories": [], "error": NO_CREDITS}
            safe = err[-1][:160] if err else "scrape failed"
            return {"ok": False, "stories": [], "error": safe}
        try:
            payload = json.loads(out.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {"ok": False, "stories": [], "error": "invalid json"}
        stories = parse_firecrawl_payload(payload)
        return {"ok": True, "stories": stories, "error": None}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output",
        default=str(ROOT / "drafts" / "scraped_headlines.json"),
    )
    parser.add_argument(
        "--limit", type=int, default=0, help="Scrape at most N sites (0=all)"
    )
    parser.add_argument(
        "--credits-mark",
        default=str(ROOT / "logs" / "firecrawl-credits-out"),
        help="File that exists while Firecrawl credits are used up",
    )
    args = parser.parse_args()
    credits_mark = Path(args.credits_mark)
    load_api_key()
    if not os.environ.get("FIRECRAWL_API_KEY"):
        raise SystemExit("FIRECRAWL_API_KEY is not set")

    partners = json.loads(
        (ROOT / "config" / "pbs_partners.json").read_text(encoding="utf-8")
    )
    schema = ROOT / "config" / "headline_schema.json"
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

    results = []
    reader = PageReader()
    credits_out = False
    for partner in targets:
        url = partner["scrape"]
        article_path = partner.get("article_path")
        print(f"scrape {partner['org']}: {url}", flush=True)
        if article_path:
            hit = read_home(url, article_path, reader)
        elif refusal := reader.refusal(url):
            hit = {"ok": False, "stories": [], "error": refusal}
        elif credits_out:
            hit = {"ok": False, "stories": [], "error": NO_CREDITS}
        else:
            try:
                hit = scrape_home(url, schema)
            except Exception as exc:
                hit = {"ok": False, "stories": [], "error": type(exc).__name__}
            credits_out = hit["error"] == NO_CREDITS
            if hit["ok"]:
                credits_mark.unlink(missing_ok=True)
        found = min(len(hit["stories"]), MAX_ARTICLES)
        hit["stories"], undated, unread = date_stories(hit["stories"], reader)
        if undated or unread:
            print(f"  left out {undated} undated and {unread} unread articles")
        # One outlet failing is a log line, not a notice: the job runs twice a day
        # and its notice is for a method that fails at every site it tried.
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

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "results": results,
    }
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(out)
    print(f"wrote {out}")
    if credits_out:
        skipped = sum(block["error"] == NO_CREDITS for block in results)
        print(f"firecrawl credits are used up: skipped {skipped} partner sites")
        credits_mark.parent.mkdir(parents=True, exist_ok=True)
        credits_mark.touch()
    # Each method must work for at least one site it tried. Sites skipped for
    # credits or because they refuse us do not count as failures.
    for plain in (True, False):
        tried = [
            block["ok"]
            for partner, block in zip(targets, results)
            if bool(partner.get("article_path")) is plain
            and block["error"] not in (NO_CREDITS, REFUSED)
        ]
        if tried and not any(tried):
            kind = "plain" if plain else "Firecrawl"
            raise SystemExit(f"every {kind} scrape failed")


if __name__ == "__main__":
    main()
