"""Drives the shim the way BookOrbit's Newznab and SABnzbd adapters do, against a fake Shelfmark.

Run: python -m unittest -v test_shim   (from this folder)
"""

import json
import os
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
        # What Shelfmark 1.7.2 says about its sources at /api/release-sources.
        self.sources_info = {
            "direct_download": {"supported_content_types": ["ebook"], "browse_results_are_releases": True},
            "libgen": {"supported_content_types": ["ebook"], "browse_results_are_releases": True},
            "audiobookbay": {"supported_content_types": ["audiobook"], "browse_results_are_releases": False},
        }
        self.searched: list[tuple[str, str, bool]] = []  # (source, content_type, browse)
        self.timeouts: list[float] = []  # the time each search was given

    def search(self, source, query, content_type, timeout, browse=True):
        self.searched.append((source, content_type, browse))
        self.timeouts.append(timeout)
        time.sleep(self.delay)
        if source == "audiobookbay":
            return [{"source": "audiobookbay", "source_id": "abb0123", "title": "Frankenstein", "format": "mp3",
                     "language": "en", "size": "329.79 MB", "size_bytes": 345_800_000, "content_type": "audiobook",
                     "protocol": "torrent", "info_url": "https://audiobookbay.example/abss/frankenstein/",
                     "extra": {"author": "Mary Shelley", "language_raw": "English"}}]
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
        return {name: {"name": name, "enabled": True, **self.sources_info.get(name, {})} for name in self.enabled}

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



# Internet Archive answers, trimmed from the real ones for these items on 2026-11-27.
IA_SEARCH = {"response": {"numFound": 5, "docs": [
    {"identifier": "sisterrosa_0710_librivox", "title": "Sister Rosa: A Ballad", "creator": "Percy Bysshe Shelley",
     "language": "eng", "downloads": 65513},
    {"identifier": "frankenstein_1107_librivox", "title": "Frankenstein", "creator": "Mary Shelley",
     "language": "eng", "downloads": 651333},
    {"identifier": "frankenstein_4_2010_librivox", "title": "Frankenstein: or, the Modern Prometheus (Version 4)",
     "creator": "Mary Wollstonecraft Shelley", "language": "eng", "downloads": 137790},
    {"identifier": "elvampiro_2009_librivox", "title": "El Vampiro", "creator": "John William Polidori",
     "language": "spa", "downloads": 154722},
    {"identifier": "../etc", "title": "Frankenstein", "creator": "Mary Shelley", "language": "eng", "downloads": 9},
]}}
IA_META = {
    # One M4B: that is the release.
    "frankenstein_1107_librivox": {"files": [
        {"name": "FrankensteinV3_64kb_librivox.m4b", "format": "Audiobook", "size": "217200000"},
        {"name": "frankenstein_01_shelley_64kb.mp3", "format": "64Kbps MP3", "size": "9000000"},
        {"name": "frankenstein_00_shelley_64kb.mp3", "format": "64Kbps MP3", "size": "8000000"},
    ]},
    # Two M4B parts: the 64 kbps MP3 tracks instead, in order.
    "frankenstein_4_2010_librivox": {"files": [
        {"name": "Frankenstein_part1_librivox.m4b", "format": "Audiobook", "size": "150000000"},
        {"name": "Frankenstein_part2_librivox.m4b", "format": "Audiobook", "size": "140000000"},
        {"name": "frankenstein_02_shelley_64kb.mp3", "format": "64Kbps MP3", "size": "300"},
        {"name": "frankenstein_01_shelley_64kb.mp3", "format": "64Kbps MP3", "size": "200"},
        {"name": "frankenstein_01_shelley.mp3", "format": "VBR MP3", "size": "999"},
        {"name": "frankenstein_03_shelley_64kb.mp3", "format": "64Kbps MP3", "size": "100"},
    ]},
}
MP3 = b"ID3\x04\x00" + b"\x00" * 95
M4B = b"\x00\x00\x00\x20ftypM4B " + b"\x00" * 88


def fake_archive(url, timeout, method="GET"):
    if url.startswith(shim.LibriVox.SEARCH):
        return io.BytesIO(json.dumps(IA_SEARCH).encode())
    if url.startswith(shim.LibriVox.META):
        return io.BytesIO(json.dumps(IA_META[url[len(shim.LibriVox.META):]]).encode())
    if url.startswith(shim.LibriVox.DOWNLOAD):
        if "broken" in url:
            return io.BytesIO(b"<html>Item not available</html>")
        return io.BytesIO(M4B if url.endswith(".m4b") else MP3)
    raise AssertionError(f"unexpected URL {url}")


class LibriVoxTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(shim.Gutenberg, "_open", side_effect=fake_archive)
        self.opened = patcher.start()
        self.addCleanup(patcher.stop)
        self.lv = shim.LibriVox()
        self.tmp = Path(tempfile.mkdtemp())

    def test_search_keeps_matching_items_and_picks_a_format(self):
        releases = self.lv.search("Frankenstein Mary Wollstonecraft Shelley", "audiobook", 5)
        self.assertEqual([r["source_id"] for r in releases],
                         ["librivox:frankenstein_4_2010_librivox", "librivox:frankenstein_1107_librivox"],
                         "best word match first; other Shelleys, other books and odd identifiers dropped")
        parts, single = releases
        self.assertEqual(parts["format"], "mp3")
        self.assertEqual(parts["files"], ["frankenstein_01_shelley_64kb.mp3", "frankenstein_02_shelley_64kb.mp3",
                                          "frankenstein_03_shelley_64kb.mp3"])
        self.assertEqual(parts["size_bytes"], 600)
        self.assertEqual(single["format"], "m4b")
        self.assertEqual(single["files"], ["FrankensteinV3_64kb_librivox.m4b"])
        self.assertEqual(single["language"], "en")
        self.assertEqual(single["extra"]["author"], "Mary Shelley")
        self.assertEqual(single["content_type"], "audiobook")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.opened.call_args_list[0].args[0]).query)["q"][0]
        self.assertIn("collection:librivoxaudio", query)

    def test_long_title_falls_back_to_title_words(self):
        queries = []

        def archive(url, timeout, method="GET"):
            if url.startswith(shim.LibriVox.SEARCH):
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["q"][0]
                queries.append(q)
                if " AND (title:" in q and "creator:" in q:  # the strict query: nothing has every word
                    return io.BytesIO(b'{"response": {"docs": []}}')
            return fake_archive(url, timeout, method)

        self.opened.side_effect = archive
        releases = self.lv.search("Frankenstein or The Modern Prometheus Mary Wollstonecraft Shelley", "audiobook", 5)
        self.assertEqual(len(queries), 2)
        self.assertIn("title:(frankenstein OR modern OR prometheus", queries[1])
        self.assertEqual([r["source_id"] for r in releases],
                         ["librivox:frankenstein_4_2010_librivox", "librivox:frankenstein_1107_librivox"],
                         "full title first; the short one has 3 of 6 words, enough; Sister Rosa has 1")

    def test_ebook_and_isbn_searches_are_not_audiobooks(self):
        self.assertEqual(self.lv.search("Frankenstein Mary Shelley", "ebook", 5), [])
        self.assertEqual(self.lv.search("9780141439471", "audiobook", 5), [])
        self.opened.assert_not_called()

    def test_download_single_m4b_is_named_after_the_book(self):
        release = next(r for r in self.lv.search("Frankenstein Mary Shelley", "audiobook", 5)
                       if r["source_id"] == "librivox:frankenstein_1107_librivox")
        self.lv.download(release, self.tmp / "job")
        self.assertEqual([f.name for f in (self.tmp / "job").iterdir()], ["Mary Shelley - Frankenstein.m4b"])

    def test_download_tracks_keep_their_names(self):
        release = self.lv.search("Frankenstein Mary Wollstonecraft Shelley", "audiobook", 5)[0]
        self.lv.download(release, self.tmp / "job")
        self.assertEqual(sorted(f.name for f in (self.tmp / "job").iterdir()), release["files"])

    def test_error_page_instead_of_audio_fails_and_leaves_nothing(self):
        release = {"source": "librivox", "source_id": "librivox:x_librivox", "title": "X", "files": ["broken_64kb.mp3"]}
        with self.assertRaises(OSError):
            self.lv.download(release, self.tmp / "job")
        self.assertEqual(list((self.tmp / "job").iterdir()), [])

    def test_bad_identifier_or_file_is_refused(self):
        with self.assertRaises(OSError):
            self.lv.download({"source_id": "librivox:../etc", "title": "X", "files": ["a.mp3"]}, self.tmp / "a")
        with self.assertRaises(OSError):
            self.lv.download({"source_id": "librivox:ok_librivox", "title": "X", "files": ["run.sh"]}, self.tmp / "b")


class AudiobookFlowTest(unittest.TestCase):
    """An audiobook request end to end: Newznab search in category 3030, grab, local download, history."""

    get, sab, search, addfile, tearDown = ShimTest.get, ShimTest.sab, ShimTest.search, ShimTest.addfile, ShimTest.tearDown

    def setUp(self):
        patcher = mock.patch.object(shim.Gutenberg, "_open", side_effect=fake_archive)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = shim.Config(api_key=KEY, sources=["gutenberg", "librivox", "libgen"], shelfmark_url="http://unused",
                               shelfmark_key="x", data_dir=self.tmp / "data", local_root=self.tmp / "sm",
                               jobs_dir=self.tmp / "jobs", search_budget=2.0)
        self.sm = FakeShelfmark(self.cfg.local_root)
        self.sm.search = lambda *args, **kwargs: []
        self.shim = shim.Shim(self.cfg, self.sm, {"gutenberg": FakeGutenberg(), "librivox": shim.LibriVox()})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), shim.make_handler(self.shim))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def test_audiobook_search_grab_and_import(self):
        items = self.search("Frankenstein Mary Wollstonecraft Shelley", cat="3030").findall("channel/item")
        self.assertEqual([i.findtext("category") for i in items], ["3030", "3030"])
        ns = {"newznab": "http://www.newznab.com/DTD/2010/feeds/attributes/"}
        attrs = {a.get("name"): a.get("value") for a in items[0].findall("newznab:attr", ns)}
        self.assertEqual((attrs["format"], attrs["files"], attrs["size"]), ("mp3", "3", "600"))
        self.assertEqual([i.findtext("guid") for i in self.search("Frankenstein Mary Shelley").findall("channel/item")],
                         ["shelfmark:gutenberg:gutenberg:84"], "an ebook search never offers audiobooks")

        u = urllib.parse.urlsplit(items[0].findtext("link"))
        status, nzb = self.get(u.path, **dict(urllib.parse.parse_qsl(u.query)))
        self.assertTrue(self.addfile(nzb, cat="audiobooks", name=OWNED + "Frankenstein")["status"])
        self.assertEqual(self.sm.queued, [], "LibriVox grabs must not go to Shelfmark")
        hist = []
        for _ in range(100):
            hist = self.sab(mode="history")["history"]["slots"]
            if hist:
                break
            time.sleep(0.05)
        self.assertEqual(hist[0]["status"], "Completed", hist)
        storage = Path(hist[0]["storage"])
        self.assertEqual(len(list(storage.iterdir())), 3)
        self.assertEqual(hist[0]["bytes"], 3 * len(MP3), "size is the whole folder")


class SourceChoiceTest(unittest.TestCase):
    """Which Shelfmark sources are asked, for which kind of book, and how."""

    get, sab, search, addfile, tearDown = ShimTest.get, ShimTest.sab, ShimTest.search, ShimTest.addfile, ShimTest.tearDown

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = shim.Config(api_key=KEY, sources=["direct_download", "libgen", "audiobookbay"],
                               shelfmark_url="http://unused", shelfmark_key="x", data_dir=self.tmp / "data",
                               local_root=self.tmp / "sm", jobs_dir=self.tmp / "jobs", search_budget=2.0)
        self.sm = FakeShelfmark(self.cfg.local_root)
        self.sm.enabled = {"direct_download", "libgen", "audiobookbay"}
        self.shim = shim.Shim(self.cfg, self.sm, {})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), shim.make_handler(self.shim))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def test_audiobook_search_only_asks_sources_that_do_audiobooks(self):
        # Shelfmark's direct_download ignores the kind of book and answers with ebooks; libgen says none.
        items = self.search("Frankenstein Mary Shelley", cat="3030").findall("channel/item")
        self.assertEqual(self.sm.searched, [("audiobookbay", "audiobook", False)])
        self.assertEqual([i.findtext("guid") for i in items], ["shelfmark:audiobookbay:abb0123"])
        self.assertEqual(items[0].findtext("category"), "3030")

    def test_ebook_search_never_asks_an_audiobook_source(self):
        items = self.search("Dune Frank Herbert", cat="7020").findall("channel/item")
        self.assertEqual(sorted(self.sm.searched), [("direct_download", "ebook", True), ("libgen", "ebook", True)])
        self.assertEqual([i.findtext("category") for i in items], ["7020", "7020"])

    def test_source_with_no_capability_information_is_still_asked(self):
        # An older Shelfmark lists no supported_content_types or browse flag: ask as before.
        self.sm.sources_info = {}
        self.search("Dune Frank Herbert", cat="3030")
        self.assertEqual(sorted(self.sm.searched), [("audiobookbay", "audiobook", True), ("direct_download", "audiobook", True),
                                                    ("libgen", "audiobook", True)])

    def test_default_sources_name_every_source_the_shim_uses(self):
        self.assertEqual(shim.split_list(shim.DEFAULT_SOURCES),
                         ["standard_ebooks", "gutenberg", "librivox", "direct_download", "libgen", "audiobookbay"])
        self.assertEqual(shim.Config(api_key="k", shelfmark_url="u", shelfmark_key="k").sources,
                         shim.split_list(shim.DEFAULT_SOURCES))
        with mock.patch.dict(os.environ, {"SHIM_API_KEY": "k", "SHELFMARK_API_KEY": "s"}, clear=True):
            self.assertEqual(shim.Config.from_env().sources, shim.split_list(shim.DEFAULT_SOURCES))
        with mock.patch.dict(os.environ, {"SHIM_API_KEY": "k", "SHELFMARK_API_KEY": "s",
                                          "SHIM_SOURCES": " gutenberg , audiobookbay ,"}, clear=True):
            self.assertEqual(shim.Config.from_env().sources, ["gutenberg", "audiobookbay"])


class SearchBudgetTest(unittest.TestCase):
    """BookOrbit gives a source 20 s for the ISBN search and the title and author search together."""

    get, sab, search, addfile, tearDown = ShimTest.get, ShimTest.sab, ShimTest.search, ShimTest.addfile, ShimTest.tearDown

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = shim.Config(api_key=KEY, sources=["direct_download", "libgen"], shelfmark_url="http://unused",
                               shelfmark_key="x", data_dir=self.tmp / "data", local_root=self.tmp / "sm",
                               jobs_dir=self.tmp / "jobs", search_budget=4.0, isbn_budget=1.0)
        self.sm = FakeShelfmark(self.cfg.local_root)
        self.sm.delay = 2.0  # Shelfmark's slow spell
        self.shim = shim.Shim(self.cfg, self.sm, {})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), shim.make_handler(self.shim))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def test_an_isbn_search_is_cut_short_so_the_title_search_has_time(self):
        started = time.monotonic()
        items = self.search("9780141439846").findall("channel/item")
        self.assertEqual(items, [], "nothing came back in time")
        self.assertLess(time.monotonic() - started, 1.6)
        self.assertEqual(self.sm.timeouts, [1.0, 1.0], "each source was told how long it has")

    def test_a_title_search_still_waits_for_slow_sources(self):
        self.sm.timeouts.clear()
        started = time.monotonic()
        items = self.search("Dune Frank Herbert").findall("channel/item")
        self.assertEqual(len(items), 2)
        self.assertGreaterEqual(time.monotonic() - started, 2.0)
        self.assertEqual(self.sm.timeouts, [4.0, 4.0])

    def test_both_searches_fit_in_what_bookorbit_gives_a_source(self):
        defaults = shim.Config(api_key="k", shelfmark_url="u", shelfmark_key="k")
        self.assertLess(defaults.isbn_budget + defaults.search_budget, 20.0, "BookOrbit's per-source deadline")
        with mock.patch.dict(os.environ, {"SHIM_API_KEY": "k", "SHELFMARK_API_KEY": "s"}, clear=True):
            cfg = shim.Config.from_env()
        self.assertEqual((cfg.isbn_budget, cfg.search_budget), (defaults.isbn_budget, defaults.search_budget))
        with mock.patch.dict(os.environ, {"SHIM_API_KEY": "k", "SHELFMARK_API_KEY": "s", "SHIM_ISBN_BUDGET": "4",
                                          "SHIM_SEARCH_BUDGET": "12"}, clear=True):
            cfg = shim.Config.from_env()
        self.assertEqual((cfg.isbn_budget, cfg.search_budget), (4.0, 12.0))


class ShelfmarkClientTest(unittest.TestCase):
    """The URLs the shim asks Shelfmark for."""

    def setUp(self):
        self.client = shim.Shelfmark("http://shelfmark:8084", "key")
        patcher = mock.patch.object(self.client, "_call", return_value={"releases": [{"source_id": "x"}]})
        self.call = patcher.start()
        self.addCleanup(patcher.stop)

    def asked(self):
        method, url = self.call.call_args.args[:2]
        parts = urllib.parse.urlsplit(url)
        return method, parts.path, dict(urllib.parse.parse_qsl(parts.query))

    def test_browse_source_is_searched_by_source_and_query(self):
        self.assertEqual(self.client.search("libgen", "Dune Frank Herbert", "ebook", 5), [{"source_id": "x"}])
        self.assertEqual(self.asked(), ("GET", "/api/releases",
                                        {"source": "libgen", "query": "Dune Frank Herbert", "content_type": "ebook"}))

    def test_browse_source_gets_an_isbn_as_an_isbn(self):
        self.client.search("direct_download", "9780441172719", "ebook", 5)
        self.assertEqual(self.asked()[2]["isbn"], "9780441172719")

    def test_other_source_is_searched_as_a_manual_book(self):
        # Shelfmark answers 400 "does not support browse release search" to source+query for these.
        self.client.search("audiobookbay", "Frankenstein Mary Shelley", "audiobook", 5, browse=False)
        self.assertEqual(self.asked(), ("GET", "/api/releases", {
            "provider": "manual", "book_id": "shim", "source": "audiobookbay", "content_type": "audiobook",
            "manual_query": "Frankenstein Mary Shelley"}))

    def test_other_source_is_not_asked_for_an_isbn(self):
        self.assertEqual(self.client.search("audiobookbay", "9780141439471", "audiobook", 5, browse=False), [])
        self.call.assert_not_called()

    def test_enabled_sources_keeps_what_shelfmark_says_about_each(self):
        self.call.return_value = [
            {"name": "audiobookbay", "enabled": True, "supported_content_types": ["audiobook"],
             "browse_results_are_releases": False},
            {"name": "prowlarr", "enabled": False, "supported_content_types": ["ebook", "audiobook"]},
            "junk", {"enabled": True}]
        self.assertEqual(list(self.client.enabled_sources()), ["audiobookbay"])
        self.assertEqual(self.client.enabled_sources()["audiobookbay"]["supported_content_types"], ["audiobook"])


class TorrentAudiobookTest(unittest.TestCase):
    """An AudiobookBay grab: Shelfmark has the torrent client fetch it, then puts the files in /books."""

    get, sab, search, addfile, tearDown = ShimTest.get, ShimTest.sab, ShimTest.search, ShimTest.addfile, ShimTest.tearDown

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.torrents = self.tmp / "downloads" / "torrents"  # the torrent client's folder, seeding
        self.cfg = shim.Config(api_key=KEY, sources=["audiobookbay"], shelfmark_url="http://unused", shelfmark_key="x",
                               data_dir=self.tmp / "data", shelfmark_root="/downloads/shelfmark",
                               local_root=self.tmp / "downloads" / "shelfmark", jobs_dir=self.tmp / "downloads" / "jobs",
                               search_budget=2.0)
        self.cfg.local_root.mkdir(parents=True)
        self.torrents.mkdir(parents=True)
        self.sm = FakeShelfmark(self.cfg.local_root)
        self.sm.enabled = {"audiobookbay"}
        self.shim = shim.Shim(self.cfg, self.sm, {})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), shim.make_handler(self.shim))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def grab(self):
        item = self.search("Frankenstein Mary Shelley", cat="3030").find("channel/item")
        u = urllib.parse.urlsplit(item.findtext("link"))
        status, nzb = self.get(u.path, **dict(urllib.parse.parse_qsl(u.query)))
        self.assertEqual(status, 200)
        self.assertTrue(self.addfile(nzb, cat="audiobooks", name=OWNED + "Frankenstein")["status"])
        return self.sm.queued[0]["source_id"]

    def shelfmark_wrote(self, relative: str, size: int, linked_from_torrent: str | None = None) -> Path:
        """What Shelfmark's import leaves: a hardlink of the seeding file (or a plain copy)."""
        target = self.cfg.local_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if linked_from_torrent:
            seeding = self.torrents / linked_from_torrent
            seeding.parent.mkdir(parents=True, exist_ok=True)
            seeding.write_bytes(b"a" * size)
            os.link(seeding, target)
        else:
            target.write_bytes(b"a" * size)
        return target

    def history(self):
        return self.sab(mode="history")["history"]["slots"]

    def test_the_release_goes_to_shelfmark_as_it_was_found(self):
        task_id = self.grab()
        self.assertEqual(task_id, "abb0123")
        self.assertEqual(self.sm.queued[0]["protocol"], "torrent")
        self.assertEqual(self.shim.jobs.snapshot()[0]["kind"], "audiobook")
        self.assertEqual(self.sab(mode="queue")["queue"]["slots"][0]["status"], "Queued")
        self.sm.status_map[task_id] = ("downloading", {"progress": 35.5})
        slot = self.sab(mode="queue")["queue"]["slots"][0]
        self.assertEqual((slot["status"], slot["percentage"]), ("Downloading", "35"))

    def test_several_tracks_are_taken_as_one_folder_and_stay_hardlinked(self):
        task_id = self.grab()
        tracks = [self.shelfmark_wrote(f"Frankenstein [Mary Shelley]/{n}.mp3", 1000 + i, linked_from_torrent=f"Frankenstein/{n}.mp3")
                  for i, n in enumerate(["01 Letter 1", "02 Letter 2", "03 Chapter 1"])]
        other = self.shelfmark_wrote("Another Book/01.mp3", 10)  # a book Shelfmark finished meanwhile
        # Shelfmark reports only the first file of what it wrote.
        self.sm.status_map[task_id] = ("complete", {"download_path": "/downloads/shelfmark/Frankenstein [Mary Shelley]/01 Letter 1.mp3"})
        hist = self.history()
        self.assertEqual(hist[0]["status"], "Completed", hist)
        storage = Path(hist[0]["storage"])
        self.assertTrue(storage.name.startswith(OWNED))
        self.assertEqual(sorted(f.name for f in storage.iterdir()), ["01 Letter 1.mp3", "02 Letter 2.mp3", "03 Chapter 1.mp3"])
        self.assertEqual(hist[0]["bytes"], 1000 + 1001 + 1002, "the size of every track, not the first")
        for name in ("01 Letter 1", "02 Letter 2", "03 Chapter 1"):
            torrent_file = self.torrents / "Frankenstein" / f"{name}.mp3"
            self.assertEqual(os.stat(storage / f"{name}.mp3").st_ino, torrent_file.stat().st_ino, "still the seeding file")
            self.assertEqual(torrent_file.stat().st_nlink, 2, "the torrent folder and the job folder; Shelfmark's link is gone")
        self.assertFalse(tracks[0].parent.exists(), "Shelfmark's folder for the book is removed")
        self.assertTrue(other.exists(), "another book's folder is left alone")

    def test_one_m4b_is_taken_as_a_file(self):
        task_id = self.grab()
        self.shelfmark_wrote("Mary Shelley - Frankenstein.m4b", 5000, linked_from_torrent="Frankenstein/book.m4b")
        self.sm.status_map[task_id] = ("complete", {"download_path": "/downloads/shelfmark/Mary Shelley - Frankenstein.m4b"})
        hist = self.history()
        self.assertEqual(hist[0]["status"], "Completed", hist)
        self.assertEqual([f.name for f in Path(hist[0]["storage"]).iterdir()], ["Mary Shelley - Frankenstein.m4b"])
        self.assertEqual(hist[0]["bytes"], 5000)
        self.assertEqual(list(self.cfg.local_root.iterdir()), [], "nothing left in Shelfmark's folder")

    def test_organize_layout_takes_the_books_own_folder_and_prunes_the_author_folder(self):
        task_id = self.grab()
        self.shelfmark_wrote("Mary Shelley/Frankenstein/Frankenstein - Part 01.mp3", 100)
        self.shelfmark_wrote("Mary Shelley/Frankenstein/Frankenstein - Part 02.mp3", 100)
        self.sm.status_map[task_id] = ("complete", {"download_path": "/downloads/shelfmark/Mary Shelley/Frankenstein/Frankenstein - Part 01.mp3"})
        hist = self.history()
        self.assertEqual(sorted(f.name for f in Path(hist[0]["storage"]).iterdir()),
                         ["Frankenstein - Part 01.mp3", "Frankenstein - Part 02.mp3"])
        self.assertEqual(list(self.cfg.local_root.iterdir()), [], "the emptied author folder goes too")

    def test_copies_are_taken_too_when_shelfmark_could_not_hardlink(self):
        task_id = self.grab()
        self.shelfmark_wrote("Group/01.mp3", 300)
        self.sm.status_map[task_id] = ("complete", {"download_path": "/downloads/shelfmark/Group/01.mp3"})
        hist = self.history()
        self.assertEqual((hist[0]["status"], hist[0]["bytes"]), ("Completed", 300))

    def test_a_path_outside_the_shared_folder_falls_back_to_fetching(self):
        task_id = self.grab()
        self.sm.status_map[task_id] = ("complete", {"download_path": "/elsewhere/Group/01.mp3"})
        hist = self.history()
        self.assertEqual(hist[0]["status"], "Completed", hist)
        self.assertEqual([f.name for f in Path(hist[0]["storage"]).iterdir()], ["01.mp3"])
        self.assertEqual(hist[0]["bytes"], len(b"fetched book"))

    def test_a_finished_download_with_nothing_in_the_folder_is_not_called_done_without_files(self):
        task_id = self.grab()
        self.sm.fetch_file = lambda task, dest: dest.write_bytes(b"")
        self.sm.status_map[task_id] = ("complete", {"download_path": "/downloads/shelfmark/Missing/01.mp3"})
        hist = self.history()
        self.assertEqual(hist[0]["status"], "Failed")
        self.assertIn("no file", hist[0]["fail_message"])

    def test_torrent_error_is_reported(self):
        task_id = self.grab()
        self.sm.status_map[task_id] = ("error", {"status_message": "Torrent stalled for 15 minutes"})
        hist = self.history()
        self.assertEqual((hist[0]["status"], hist[0]["fail_message"]), ("Failed", "Torrent stalled for 15 minutes"))


class EbookInASharedFolderTest(unittest.TestCase):
    """Ebooks keep the old rule: one file, even when Shelfmark's layout puts several books in a folder."""

    get, sab, search, addfile, tearDown, grab_first = (
        ShimTest.get, ShimTest.sab, ShimTest.search, ShimTest.addfile, ShimTest.tearDown, ShimTest.grab_first)

    def setUp(self):
        ShimTest.setUp(self)

    def test_only_the_ebook_itself_is_taken(self):
        self.grab_first()
        task_id = self.sm.queued[0]["source_id"]
        folder = self.cfg.local_root / "Frank Herbert"
        folder.mkdir()
        (folder / "Dune.epub").write_bytes(b"x" * 100)
        (folder / "Messiah.epub").write_bytes(b"y" * 100)
        self.sm.status_map[task_id] = ("complete", {"download_path": "/books/Frank Herbert/Dune.epub"})
        hist = self.sab(mode="history")["history"]["slots"]
        self.assertEqual(hist[0]["status"], "Completed", hist)
        self.assertEqual([f.name for f in Path(hist[0]["storage"]).iterdir()], ["Dune.epub"])
        self.assertEqual([f.name for f in folder.iterdir()], ["Messiah.epub"], "the other book stays where it is")


class FolderHelpersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        cfg = shim.Config(api_key=KEY, shelfmark_url="http://unused", shelfmark_key="x", data_dir=self.tmp / "data",
                          local_root=self.tmp / "sm", jobs_dir=self.tmp / "jobs")
        cfg.local_root.mkdir()
        self.jobs = shim.Jobs(cfg, FakeShelfmark(cfg.local_root), {})
        self.root = cfg.local_root

    def test_dir_size_counts_nested_files_and_not_links(self):
        folder = self.tmp / "f"
        (folder / "CD1").mkdir(parents=True)
        (folder / "a.mp3").write_bytes(b"1" * 10)
        (folder / "CD1" / "b.mp3").write_bytes(b"2" * 20)
        (folder / "link.mp3").symlink_to(folder / "a.mp3")
        self.assertEqual(shim.dir_size(folder), 30)

    def test_collect_keeps_the_layout_inside_the_folder_and_skips_links(self):
        book = self.root / "Book"
        (book / "CD1").mkdir(parents=True)
        (book / "CD2").mkdir()
        (book / "CD1" / "01.mp3").write_bytes(b"1")
        (book / "CD2" / "01.mp3").write_bytes(b"2")
        (book / "cover.mp3").symlink_to("/etc/hostname")
        dest = self.tmp / "dest"
        dest.mkdir()
        self.assertEqual(self.jobs._collect(book, dest), "hardlink")
        self.assertEqual(sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file()), ["CD1/01.mp3", "CD2/01.mp3"])
        self.assertFalse(book.exists())

    def test_collect_reports_a_copy_when_any_file_had_to_be_copied(self):
        book = self.root / "Book"
        book.mkdir()
        (book / "01.mp3").write_bytes(b"1")
        (book / "02.mp3").write_bytes(b"2")
        dest = self.tmp / "dest"
        dest.mkdir()
        real_link = os.link
        calls = []

        def link(src, dst):
            calls.append(src)
            if len(calls) == 2:
                raise OSError(18, "Invalid cross-device link")  # EXDEV
            real_link(src, dst)

        with mock.patch("shim.os.link", side_effect=link):
            self.assertEqual(self.jobs._collect(book, dest), "copy")
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["01.mp3", "02.mp3"])

    def test_collect_of_something_that_is_not_there_takes_nothing(self):
        dest = self.tmp / "dest"
        dest.mkdir()
        self.assertIsNone(self.jobs._collect(self.root / "Nope", dest))
        link = self.root / "link"
        link.symlink_to(self.tmp)
        self.assertIsNone(self.jobs._collect(link, dest), "a symlink out of the folder is never followed")
        self.assertTrue(self.tmp.exists())


if __name__ == "__main__":
    unittest.main()
