"""Drives the shim the way BookOrbit's Newznab and SABnzbd adapters do, against a fake Shelfmark.

Run: python -m unittest -v test_shim   (from this folder)
"""

import json
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer
from pathlib import Path

import io
from unittest import mock

import shim

KEY = "test-key"
OWNED = "bookorbit-3-" + "a" * 64 + "-"


class FakeShelfmark:
    def __init__(self, root: Path):
        self.root = root  # what Shelfmark calls /books
        self.queued: list[dict] = []
        self.cancelled: list[str] = []
        self.status_map: dict[str, dict] = {}
        self.delay = 0.0
        self.enabled = {"direct_download", "libgen"}

    def search(self, source, query, content_type, timeout):
        time.sleep(self.delay)
        if source == "libgen":
            return [{"source": "libgen", "source_id": "libgen:abc", "title": "Dune", "format": "epub",
                     "language": "en", "size": "1.5 MB", "extra": {"author": "Frank Herbert", "year": "1965"}}]
        return [{"source": "direct_download", "source_id": "md5aaa", "title": "Dune", "format": "epub",
                 "size": "2.0MB", "info_url": "https://example.org/md5/aaa",
                 "extra": {"author": "Frank Herbert", "year": "1965", "language": "en"}}]

    def queue(self, release):
        self.queued.append(release)
        self.status_map[release["source_id"]] = ("queued", {"progress": 0})
        return {"status": "queued"}

    def status(self):
        out: dict = {}
        for task_id, (bucket, task) in self.status_map.items():
            out.setdefault(bucket, {})[task_id] = task
        return out

    def enabled_sources(self):
        return set(self.enabled)

    def cancel(self, task_id):
        self.cancelled.append(task_id)

    def fetch_file(self, task_id, dest):
        dest.write_bytes(b"fetched book")


class FakeGutenberg:
    def __init__(self):
        self.fail = False

    def search(self, query, content_type, timeout):
        if content_type != "ebook":
            return []
        return [{"source": "gutenberg", "source_id": "gutenberg:84", "title": "Frankenstein; Or, The Modern Prometheus",
                 "format": "epub", "language": "en", "size_bytes": 480000,
                 "download_url": "https://www.gutenberg.org/ebooks/84.epub3.images",
                 "extra": {"author": "Mary Wollstonecraft Shelley"}}]

    def download(self, release, dest_dir):
        if self.fail:
            raise OSError("connection reset")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / "Mary Wollstonecraft Shelley - Frankenstein.epub"
        dest.write_bytes(b"PK" + b"e" * 1000)
        return dest


class ShimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "downloads" / "shelfmark").mkdir(parents=True)
        self.cfg = shim.Config(
            api_key=KEY, sources=["gutenberg", "direct_download", "libgen"], shelfmark_url="http://unused", shelfmark_key="x",
            data_dir=self.tmp / "data", shelfmark_root="/books",
            local_root=self.tmp / "downloads" / "shelfmark", jobs_dir=self.tmp / "downloads" / "jobs",
            search_budget=2.0, lost_after=60,
        )
        self.sm = FakeShelfmark(self.cfg.local_root)
        self.gb = FakeGutenberg()
        self.shim = shim.Shim(self.cfg, self.sm, {"gutenberg": self.gb})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), shim.make_handler(self.shim))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def get(self, path, **params):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        try:
            with urllib.request.urlopen(url) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def sab(self, **params):
        status, body = self.get("/api", output="json", apikey=KEY, **params)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def search(self, q="Dune Frank Herbert", cat="7020"):
        status, body = self.get("/api", t="search", q=q, limit="100", extended="1", apikey=KEY, cat=cat)
        self.assertEqual(status, 200)
        return ET.fromstring(body)

    def addfile(self, nzb: bytes, cat="books", name=OWNED + "Dune"):
        boundary = uuid.uuid4().hex
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"name\"; filename=\"Dune.nzb\"\r\n"
                f"Content-Type: application/x-nzb\r\n\r\n").encode() + nzb + f"\r\n--{boundary}--\r\n".encode()
        q = urllib.parse.urlencode({"mode": "addfile", "output": "json", "apikey": KEY, "cat": cat, "nzbname": name})
        req = urllib.request.Request(f"{self.base}/api?{q}", data=body, method="POST",
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())

    def grab_first(self, source="md5aaa"):
        item = next(i for i in self.search().findall("channel/item") if source in i.findtext("guid"))
        status, nzb = self.get(urllib.parse.urlsplit(item.findtext("link")).path,
                               **dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(item.findtext("link")).query)))
        self.assertEqual(status, 200)
        return self.addfile(nzb)

    # --- Newznab --------------------------------------------------------------------------
    def test_caps(self):
        status, body = self.get("/api", t="caps", apikey=KEY)
        self.assertEqual(status, 200)
        self.assertEqual(ET.fromstring(body).tag, "caps")

    def test_wrong_key_is_a_newznab_auth_error(self):
        status, body = self.get("/api", t="caps", apikey="nope")
        self.assertEqual(status, 401)
        self.assertIn(b'code="100"', body)

    def test_search_items_carry_book_attrs(self):
        items = [i for i in self.search().findall("channel/item") if "gutenberg" not in i.findtext("guid")]
        self.assertEqual(len(items), 2)
        ns = {"newznab": "http://www.newznab.com/DTD/2010/feeds/attributes/"}
        attrs = {a.get("name"): a.get("value") for a in items[0].findall("newznab:attr", ns)}
        self.assertEqual(attrs["booktitle"], "Dune")
        self.assertEqual(attrs["author"], "Frank Herbert")
        self.assertEqual(attrs["format"], "epub")
        self.assertTrue(int(attrs["size"]) > 1_000_000)
        self.assertTrue(items[0].findtext("link").startswith(self.base + "/nzb/"))

    def test_search_respects_budget(self):
        self.sm.delay = 3.0
        started = time.monotonic()
        guids = [i.findtext("guid") for i in self.search().findall("channel/item")]
        self.assertEqual(guids, ["shelfmark:gutenberg:gutenberg:84"], "slow Shelfmark sources are dropped, fast ones kept")
        self.assertLess(time.monotonic() - started, 2.8)

    def test_nzb_is_valid_for_bookorbit(self):
        link = self.search().find("channel/item").findtext("link")
        u = urllib.parse.urlsplit(link)
        status, nzb = self.get(u.path, **dict(urllib.parse.parse_qsl(u.query)))
        self.assertEqual(status, 200)
        self.assertRegex(nzb[:4096].decode(), r"<nzb\b")
        ET.fromstring(nzb)
        self.assertEqual(shim.read_nzb(nzb)["source_id"], "gutenberg:84", "results follow the configured source order")

    # --- SABnzbd --------------------------------------------------------------------------
    def test_connection_test_calls(self):
        self.assertTrue(self.sab(mode="version")["version"])
        names = [c["name"] for c in self.sab(mode="get_config", section="categories")["config"]["categories"]]
        self.assertIn("books", names)

    def test_grab_queue_complete_history(self):
        result = self.grab_first()
        self.assertTrue(result["status"])
        self.assertEqual(len(result["nzo_ids"]), 1)
        task_id = self.sm.queued[0]["source_id"]

        slots = self.sab(mode="queue", start="0", limit="1001")["queue"]["slots"]
        self.assertEqual(slots[0]["filename"], OWNED + "Dune")
        self.assertEqual(slots[0]["cat"], "books")
        self.assertEqual(slots[0]["status"], "Queued")

        self.sm.status_map[task_id] = ("downloading", {"progress": 40})
        self.assertEqual(self.sab(mode="queue")["queue"]["slots"][0]["status"], "Downloading")

        book = self.cfg.local_root / "Frank Herbert - Dune (1965).epub"
        book.write_bytes(b"x" * 5000)
        self.sm.status_map[task_id] = ("complete", {"download_path": "/books/Frank Herbert - Dune (1965).epub"})
        self.assertEqual(self.sab(mode="queue")["queue"]["slots"], [])
        hist = self.sab(mode="history", start="0", limit="1001")["history"]["slots"]
        self.assertEqual(hist[0]["status"], "Completed")
        self.assertEqual(hist[0]["category"], "books")
        self.assertTrue(hist[0]["name"].startswith(OWNED))
        storage = Path(hist[0]["storage"])
        self.assertTrue(storage.name.startswith(OWNED))
        self.assertEqual((storage / book.name).read_bytes(), b"x" * 5000)
        self.assertEqual(hist[0]["bytes"], 5000)
        self.assertFalse(book.exists(), "Shelfmark's copy is left behind")

    def test_failed_download_reports_message(self):
        self.grab_first()
        task_id = self.sm.queued[0]["source_id"]
        self.sm.status_map[task_id] = ("error", {"status_message": "All mirrors failed"})
        hist = self.sab(mode="history")["history"]["slots"]
        self.assertEqual(hist[0]["status"], "Failed")
        self.assertEqual(hist[0]["fail_message"], "All mirrors failed")

    def test_complete_without_local_file_fetches_it(self):
        self.grab_first()
        task_id = self.sm.queued[0]["source_id"]
        self.sm.status_map[task_id] = ("complete", {"download_path": None})
        hist = self.sab(mode="history")["history"]["slots"]
        self.assertEqual(hist[0]["status"], "Completed")
        self.assertEqual(hist[0]["bytes"], len(b"fetched book"))

    def test_delete_from_queue_cancels_in_shelfmark(self):
        nzo = self.grab_first()["nzo_ids"][0]
        self.assertTrue(self.sab(mode="queue", name="delete", value=nzo, del_files="1")["status"])
        self.assertEqual(self.sm.cancelled, [self.sm.queued[0]["source_id"]])
        self.assertEqual(self.sab(mode="queue")["queue"]["slots"], [])

    def test_failing_public_domain_source_sits_out(self):
        self.gb.search = lambda *a: (_ for _ in ()).throw(shim.ShelfmarkError("Gutendex: timed out"))
        self.search()
        self.assertNotIn("gutenberg", self.shim.active_sources())
        self.shim._resting["gutenberg"] = time.monotonic() - 1
        self.assertIn("gutenberg", self.shim.active_sources())

    def test_disabled_shelfmark_sources_are_skipped(self):
        self.sm.enabled = set()
        guids = [i.findtext("guid") for i in self.search().findall("channel/item")]
        self.assertEqual(guids, ["shelfmark:gutenberg:gutenberg:84"])

    def test_gutenberg_grab_downloads_locally(self):
        self.assertTrue(self.grab_first("gutenberg")["status"])
        self.assertEqual(self.sm.queued, [], "Gutenberg grabs must not go to Shelfmark")
        hist = []
        for _ in range(50):
            hist = self.sab(mode="history")["history"]["slots"]
            if hist:
                break
            time.sleep(0.05)
        self.assertEqual(hist[0]["status"], "Completed")
        storage = Path(hist[0]["storage"])
        self.assertTrue(storage.name.startswith(OWNED))
        self.assertEqual([f.suffix for f in storage.iterdir()], [".epub"])

    def test_gutenberg_failure_is_reported(self):
        self.gb.fail = True
        self.grab_first("gutenberg")
        for _ in range(50):
            hist = self.sab(mode="history")["history"]["slots"]
            if hist:
                break
            time.sleep(0.05)
        self.assertEqual(hist[0]["status"], "Failed")
        self.assertIn("connection reset", hist[0]["fail_message"])

    def test_jobs_survive_restart(self):
        self.grab_first()
        again = shim.Shim(self.cfg, self.sm, {"gutenberg": self.gb})
        self.assertEqual(len(again.jobs.snapshot()), 1)


SE_PAGE = b"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><body><ol class="ebooks-list grid">
<li typeof="schema:Book" about="/ebooks/george-orwell/nineteen-eighty-four" class="ribbon not-pd">
 <p><a href="/ebooks/george-orwell/nineteen-eighty-four" property="schema:url"><span property="schema:name">Nineteen Eighty-Four</span></a></p>
 <p class="author" typeof="schema:Person" property="schema:author" resource="/ebooks/george-orwell"><a property="schema:url"><span property="schema:name">George Orwell</span></a></p>
</li>
<li typeof="schema:Book" about="/ebooks/leo-tolstoy/war-and-peace/louise-maude_aylmer-maude">
 <p><a property="schema:url"><span property="schema:name">War and Peace</span></a></p>
 <p class="author" typeof="schema:Person" property="schema:author"><a property="schema:url"><span property="schema:name">Leo Tolstoy</span></a></p>
</li>
</ol></body></html>"""


class StandardEbooksParseTest(unittest.TestCase):
    """Markup copied from standardebooks.org on 2026-11-27."""

    def test_parses_books_and_skips_not_yet_public_domain(self):
        with mock.patch.object(shim.Gutenberg, "_open", return_value=io.BytesIO(SE_PAGE)), \
             mock.patch.object(shim, "_add_sizes"):
            releases = shim.StandardEbooks().search("tolstoy orwell", "ebook", 5)
        self.assertEqual([r["title"] for r in releases], ["War and Peace"])
        r = releases[0]
        self.assertEqual(r["extra"]["author"], "Leo Tolstoy")
        self.assertEqual(r["source_id"], "se:leo-tolstoy/war-and-peace/louise-maude_aylmer-maude")
        self.assertTrue(r["download_url"].endswith(
            "/ebooks/leo-tolstoy/war-and-peace/louise-maude_aylmer-maude/downloads/"
            "leo-tolstoy_war-and-peace_louise-maude_aylmer-maude.epub?source=download"))


if __name__ == "__main__":
    unittest.main()
