import datetime as dt
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import update_experiments as ue  # noqa: E402

TODAY = dt.date(2026, 12, 16)
README = "# Hi\n\nBefore\n\n<!-- EXPERIMENTS:START -->\nold\n<!-- EXPERIMENTS:END -->\n\nAfter\n"


def item(slug="one", date="2026-12-10", title="Title", summary="Summary."):
    return {"slug": slug, "date": date, "title": title, "summary": summary}


def feed(*items):
    return json.dumps({"experiments": list(items)}).encode()


class FakeWeb:
    """Offline stand-in for http_get. Maps URL to (status, ctype, body) or an exception."""

    def __init__(self, feed_body, pages_ok=True):
        self.routes = {ue.FEED_URL: (200, "application/json", feed_body)}
        self.pages_ok = pages_ok
        self.calls = []

    def __call__(self, url, limit):
        self.calls.append(url)
        if url in self.routes:
            route = self.routes[url]
            if isinstance(route, Exception):
                raise route
            status, ctype, body = route
            return status, ctype, body, url
        if url.startswith(ue.SITE + "/experiments/") and self.pages_ok:
            return 200, "text/html; charset=utf-8", b"<html></html>", url
        raise ue.FeedUnavailable(f"{url} returned HTTP 404")


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.readme = os.path.join(self.dir.name, "README.md")
        self.write(README)

    def write(self, text):
        with open(self.readme, "w", encoding="utf-8", newline="") as h:
            h.write(text)

    def read(self):
        with open(self.readme, encoding="utf-8", newline="") as h:
            return h.read()

    def run_refresh(self, web):
        return ue.refresh(self.readme, web, TODAY)


class ParseTests(unittest.TestCase):
    def test_valid_feed_limited_to_five(self):
        items = [item(slug=f"s-{i}", date=f"2026-12-{15 - i:02d}") for i in range(8)]
        out = ue.parse_feed(feed(*items), TODAY)
        self.assertEqual([i["slug"] for i in out], [f"s-{i}" for i in range(5)])

    def test_rejects_bad_shapes(self):
        bad = [
            b"not json",
            b"[]",
            b'{"experiments": {}}',
            b'{"experiments": []}',
            feed("string"),
            feed(item(slug="../etc")),
            feed(item(slug="Upper")),
            feed(item(slug="a/b")),
            feed(item(slug="a--")),
            feed(item(date="2026-13-01")),
            feed(item(date="16/12/2026")),
            feed(item(date="2027-02-01")),
            feed(item(title="")),
            feed(item(title=5)),
            feed(item(title="x" * 121)),
            feed(item(summary="x" * 241)),
            feed(item(title="bad\x00title")),
            feed(item(summary="rtl ‮ trick")),
            feed(item(slug="a"), item(slug="a", date="2026-12-01")),
            feed(item(slug="old", date="2026-12-01"), item(slug="new", date="2026-12-10")),
        ]
        for raw in bad:
            with self.subTest(raw=raw[:60]):
                with self.assertRaises(ue.FeedInvalid):
                    ue.parse_feed(raw, TODAY)

    def test_whitespace_collapsed(self):
        out = ue.parse_feed(feed(item(title="A\n  B", summary="C\tD")), TODAY)
        self.assertEqual((out[0]["title"], out[0]["summary"]), ("A B", "C D"))


class RenderTests(unittest.TestCase):
    def test_format_and_url_built_from_slug(self):
        out = ue.render_block(ue.parse_feed(feed(item(slug="agents-md", date="2026-12-01")), TODAY))
        self.assertEqual(
            out, "- [Title](https://placona.co.uk/experiments/agents-md/) (1 Dec 2026): Summary."
        )

    def test_markdown_and_html_are_neutralised(self):
        nasty = item(
            title="[x](https://evil.example) <script>alert(1)</script> **b** `c`",
            summary="![i](http://e/x.png) <!-- EXPERIMENTS:END --> @someone www.evil.com "
            "https://evil.example &amp; # head | cell",
        )
        out = ue.render_block(ue.parse_feed(feed(nasty), TODAY))
        self.assertEqual(out.count("\n"), 0)
        self.assertNotIn("<", out.replace("\\<", ""))
        self.assertNotIn("<!--", out)
        for raw in ("](https://evil", "![", "www.evil", "https://evil", " &amp;", " @someone"):
            self.assertNotIn(raw, out)
        self.assertIn("\\@someone", out)
        # Only the one real link, to our own canonical page.
        self.assertEqual(out.count("]("), 1)
        self.assertIn("(https://placona.co.uk/experiments/one/)", out)

    def test_escaped_text_keeps_readable_punctuation(self):
        self.assertEqual(ue.escape_markdown("Don't, stop. Why? \"ok\""), "Don't, stop. Why? \"ok\"")


class RefreshTests(Case):
    def test_updates_marked_block_only(self):
        web = FakeWeb(feed(item(slug="a", title="A"), item(slug="b", date="2026-12-01", title="B")))
        self.assertTrue(self.run_refresh(web))
        text = self.read()
        self.assertTrue(text.startswith("# Hi\n\nBefore\n\n<!-- EXPERIMENTS:START -->\n- [A]"))
        self.assertTrue(text.endswith("<!-- EXPERIMENTS:END -->\n\nAfter\n"))
        self.assertNotIn("old", text)
        self.assertIn("/experiments/b/", text)

    def test_identical_data_is_a_noop(self):
        web = FakeWeb(feed(item()))
        self.assertTrue(self.run_refresh(web))
        first = self.read()
        mtime = os.stat(self.readme).st_mtime_ns
        self.assertFalse(self.run_refresh(FakeWeb(feed(item()))))
        self.assertEqual(self.read(), first)
        self.assertEqual(os.stat(self.readme).st_mtime_ns, mtime)

    def test_feed_unavailable_preserves_profile(self):
        for route in (
            (404, "text/html", b"nope"),
            (500, "text/plain", b""),
            ue.FeedUnavailable("timeout"),
        ):
            web = FakeWeb(b"")
            web.routes[ue.FEED_URL] = route
            with self.subTest(route=route):
                with self.assertRaises(ue.FeedUnavailable):
                    self.run_refresh(web)
                self.assertEqual(self.read(), README)

    def test_invalid_feed_preserves_profile(self):
        with self.assertRaises(ue.FeedInvalid):
            self.run_refresh(FakeWeb(b'{"experiments": [{"slug": "x"}]}'))
        self.assertEqual(self.read(), README)

    def test_dead_experiment_page_preserves_profile(self):
        with self.assertRaises(ue.FeedUnavailable):
            self.run_refresh(FakeWeb(feed(item()), pages_ok=False))
        self.assertEqual(self.read(), README)

    def test_page_redirect_or_non_html_is_rejected(self):
        web = FakeWeb(feed(item()))
        url = ue.PAGE_URL.format(slug="one")
        web.routes[url] = (200, "application/json", b"{}")
        with self.assertRaises(ue.FeedUnavailable):
            self.run_refresh(web)
        self.assertEqual(self.read(), README)

        def redirecting(u, limit):
            if u == ue.FEED_URL:
                return 200, "application/json", feed(item()), u
            return 200, "text/html", b"", u + "other/"

        with self.assertRaises(ue.FeedUnavailable):
            ue.refresh(self.readme, redirecting, TODAY)

    def test_marker_problems(self):
        cases = [
            "no markers\n",
            README + README,
            "<!-- EXPERIMENTS:END -->\nx\n<!-- EXPERIMENTS:START -->\n",
            "<!-- EXPERIMENTS:START -->\nonly start\n",
        ]
        for text in cases:
            self.write(text)
            with self.subTest(text=text[:40]):
                with self.assertRaises(ue.MarkerError):
                    self.run_refresh(FakeWeb(feed(item())))
                self.assertEqual(self.read(), text)

    def test_crlf_preserved(self):
        self.write(README.replace("\n", "\r\n"))
        self.run_refresh(FakeWeb(feed(item(), item(slug="two", date="2026-12-01"))))
        text = self.read()
        self.assertNotIn("\r\r", text)
        self.assertEqual(text.count("\n"), text.count("\r\n"))


class MainTests(Case):
    def test_exit_codes_and_output_file(self):
        out = os.path.join(self.dir.name, "out")
        os.environ["GITHUB_OUTPUT"] = out
        self.addCleanup(os.environ.pop, "GITHUB_OUTPUT", None)
        original = ue.http_get

        def run(web):
            ue.http_get = web
            self.addCleanup(setattr, ue, "http_get", original)
            # refresh() binds http_get as its default at definition time, so patch the default.
            ue.refresh.__defaults__ = (web, None)
            return ue.main(["--readme", self.readme])

        self.addCleanup(setattr, ue.refresh, "__defaults__", ue.refresh.__defaults__)
        down = FakeWeb(b"")
        down.routes[ue.FEED_URL] = (404, "text/html", b"")
        self.assertEqual(run(down), 0)
        self.assertEqual(self.read(), README)
        self.assertEqual(run(FakeWeb(b"{}")), 1)
        self.assertEqual(run(FakeWeb(feed(item()))), 0)
        self.assertIn("EXPERIMENTS:START -->\n- [Title]", self.read())
        self.write("nothing\n")
        self.assertEqual(run(FakeWeb(feed(item()))), 2)
        with open(out) as h:
            self.assertEqual(h.read().split(), ["changed=false", "changed=false", "changed=true", "changed=false"])


if __name__ == "__main__":
    unittest.main()
