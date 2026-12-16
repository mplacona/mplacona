#!/usr/bin/env python3
"""Refresh the "Latest experiments" block in README.md from placona.co.uk.

Reads https://placona.co.uk/experiments.json (a JSON object with an
"experiments" array, newest first), validates it, checks that each canonical
experiment page is live, and rewrites only the text between the
EXPERIMENTS markers in README.md.

Exit codes:
  0  README updated, already up to date, or feed unavailable (README untouched)
  1  feed answered but its data is invalid (README untouched)
  2  README markers are missing or malformed
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

SITE = "https://placona.co.uk"
FEED_URL = f"{SITE}/experiments.json"
PAGE_URL = SITE + "/experiments/{slug}/"
START = "<!-- EXPERIMENTS:START -->"
END = "<!-- EXPERIMENTS:END -->"

MAX_ITEMS = 5
MAX_FEED_BYTES = 256 * 1024
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_TITLE = 120
MAX_SUMMARY = 240
TIMEOUT = 20

SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# ASCII punctuation left unescaped for readability. Everything else is
# backslash-escaped, which CommonMark guarantees renders as the literal char.
KEEP = set("',.?;\"")


class FeedUnavailable(Exception):
    """Network or HTTP problem. The profile is left as it is."""


class FeedInvalid(Exception):
    """The feed answered but the data is not acceptable."""


class MarkerError(Exception):
    """README markers missing, duplicated or out of order."""


class _SameHostHTTPS(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != "https" or target.netloc != urllib.parse.urlsplit(SITE).netloc:
            raise urllib.error.URLError(f"refusing redirect to {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_get(url: str, limit: int) -> tuple[int, str, bytes, str]:
    """Return (status, content_type, body, final_url). Raises FeedUnavailable."""
    if not url.startswith(SITE + "/"):
        raise FeedUnavailable(f"refusing non-site URL {url}")
    opener = urllib.request.build_opener(_SameHostHTTPS())
    req = urllib.request.Request(
        url, headers={"User-Agent": "profile-readme-refresh", "Accept": "*/*"}
    )
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            body = resp.read(limit + 1)
            if len(body) > limit:
                raise FeedInvalid(f"{url} is larger than {limit} bytes")
            return resp.status, resp.headers.get("Content-Type", ""), body, resp.geturl()
    except urllib.error.HTTPError as exc:
        raise FeedUnavailable(f"{url} returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise FeedUnavailable(f"{url} unreachable: {exc}") from exc


def _clean_text(value, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise FeedInvalid(f"{field} must be a string")
    for ch in value:
        if ch in "\t\r\n":
            continue
        if unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}:
            raise FeedInvalid(f"{field} contains a control or invisible character")
    text = " ".join(value.split())
    if not text:
        raise FeedInvalid(f"{field} is empty")
    if len(text) > maximum:
        raise FeedInvalid(f"{field} is longer than {maximum} characters")
    return text


def escape_markdown(text: str) -> str:
    """Make untrusted text render literally: no links, HTML, mentions or emphasis."""
    out = []
    for ch in text:
        if ch.isascii() and not ch.isalnum() and ch not in " " and ch not in KEEP:
            out.append("\\" + ch)
        else:
            out.append(ch)
    escaped = "".join(out)
    # GFM autolinks "www.example.com" without a scheme; break the dot.
    return re.sub(r"(?i)(www)\.", r"\1\\.", escaped)


def parse_feed(raw: bytes, today: dt.date | None = None) -> list[dict]:
    today = today or dt.date.today()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FeedInvalid(f"feed is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("experiments"), list):
        raise FeedInvalid('feed must be an object with an "experiments" array')
    items = data["experiments"]
    if not items:
        raise FeedInvalid("experiments array is empty")

    parsed, seen = [], set()
    for index, item in enumerate(items[: MAX_ITEMS * 4]):
        where = f"experiments[{index}]"
        if not isinstance(item, dict):
            raise FeedInvalid(f"{where} must be an object")
        slug = item.get("slug")
        if not isinstance(slug, str) or not SLUG_RE.match(slug) or len(slug) > 100:
            raise FeedInvalid(f"{where}.slug is not a lowercase hyphenated slug")
        if slug in seen:
            raise FeedInvalid(f"{where}.slug {slug!r} is duplicated")
        seen.add(slug)
        date_raw = item.get("date")
        if not isinstance(date_raw, str) or not DATE_RE.match(date_raw):
            raise FeedInvalid(f"{where}.date must be YYYY-MM-DD")
        try:
            date = dt.date.fromisoformat(date_raw)
        except ValueError as exc:
            raise FeedInvalid(f"{where}.date is not a real date") from exc
        if date > today + dt.timedelta(days=1):
            raise FeedInvalid(f"{where}.date is in the future")
        parsed.append(
            {
                "slug": slug,
                "date": date,
                "title": _clean_text(item.get("title"), f"{where}.title", MAX_TITLE),
                "summary": _clean_text(item.get("summary"), f"{where}.summary", MAX_SUMMARY),
            }
        )
    for newer, older in zip(parsed, parsed[1:]):
        if older["date"] > newer["date"]:
            raise FeedInvalid("experiments are not ordered newest first")
    return parsed[:MAX_ITEMS]


def check_live(items: list[dict], getter=http_get) -> None:
    """Every rendered experiment page must answer 200 as HTML on its own URL."""
    for item in items:
        url = PAGE_URL.format(slug=item["slug"])
        status, ctype, _body, final = getter(url, MAX_PAGE_BYTES)
        if status != 200 or "html" not in ctype.lower() or final != url:
            raise FeedUnavailable(f"{url} is not live (HTTP {status}, {ctype!r}, {final})")


def render_block(items: list[dict]) -> str:
    lines = []
    for item in items:
        url = PAGE_URL.format(slug=item["slug"])
        date = f"{item['date'].day} {item['date']:%b %Y}"
        lines.append(
            f"- [{escape_markdown(item['title'])}]({url}) ({date}): "
            f"{escape_markdown(item['summary'])}"
        )
    return "\n".join(lines)


def replace_block(readme: str, block: str) -> str:
    if readme.count(START) != 1 or readme.count(END) != 1:
        raise MarkerError(f"README must contain exactly one {START} and one {END}")
    start, end = readme.index(START), readme.index(END)
    if start > end:
        raise MarkerError("EXPERIMENTS markers are out of order")
    head, tail = readme[:start], readme[end + len(END) :]
    newline = "\r\n" if "\r\n" in readme else "\n"
    body = block.replace("\n", newline)
    return f"{head}{START}{newline}{body}{newline}{END}{tail}"


def write_atomic(path: str, text: str) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".readme-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def refresh(readme_path: str, getter=http_get, today: dt.date | None = None) -> bool:
    """Return True if the README was rewritten. Raises on any problem, writing nothing."""
    status, _ctype, body, final = getter(FEED_URL, MAX_FEED_BYTES)
    if status != 200 or final != FEED_URL:
        raise FeedUnavailable(f"{FEED_URL} answered HTTP {status} at {final}")
    items = parse_feed(body, today)
    check_live(items, getter)
    with open(readme_path, encoding="utf-8", newline="") as handle:
        current = handle.read()
    updated = replace_block(current, render_block(items))
    if updated == current:
        return False
    write_atomic(readme_path, updated)
    return True


def set_output(changed: bool) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"changed={'true' if changed else 'false'}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--readme", default="README.md")
    args = parser.parse_args(argv)
    try:
        changed = refresh(args.readme)
    except FeedUnavailable as exc:
        print(f"::warning::Experiments feed unavailable, README left unchanged: {exc}")
        set_output(False)
        return 0
    except FeedInvalid as exc:
        print(f"::error::Experiments feed rejected, README left unchanged: {exc}")
        set_output(False)
        return 1
    except MarkerError as exc:
        print(f"::error::{exc}")
        set_output(False)
        return 2
    print("README updated." if changed else "README already up to date.")
    set_output(changed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
