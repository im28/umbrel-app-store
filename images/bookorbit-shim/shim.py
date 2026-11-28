"""Newznab indexer + SABnzbd download client in front of Shelfmark.

BookOrbit's Book Requests can search Newznab indexers and send grabs to SABnzbd. This shim
speaks both protocols on one `/api` endpoint and turns them into Shelfmark API calls:

  t=caps / t=search      -> GET  /api/releases?source=<s>&query=...   (each enabled source in parallel)
                            for sources whose search results are releases (direct_download, libgen); any
                            other source (AudiobookBay, ...) is asked through Shelfmark's manual search
                            (provider=manual&manual_query=...). A source is only asked for a kind of book
                            it supports (AudiobookBay: audiobooks only; direct_download: ebooks only).
                            Plus the shim's own public-domain sources: Standard Ebooks, Project Gutenberg,
                            and LibriVox for audiobooks
  NZB link (/nzb/<id>)   -> a tiny NZB that carries the Shelfmark release, not Usenet segments
  mode=addfile           -> POST /api/releases/download with that release
  mode=queue / history   -> GET  /api/status, mapped onto SABnzbd slots
  mode=*&name=delete     -> DELETE /api/download/<id>/cancel, and forget the job

A finished book is hardlinked (or copied) out of Shelfmark's folder into
<JOBS_DIR>/<job name>/, and that folder is what history reports as `storage`. A book that finished as
several files (a torrent of MP3 tracks) lands in one folder of Shelfmark's; the whole folder is taken.
BookOrbit maps the shim's path onto its own with a download-client path mapping.

Standard library only, so the container is just python:3-alpine with this file mounted.
"""

from __future__ import annotations

import base64
import concurrent.futures
import email.parser
import email.policy
import errno
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

log = logging.getLogger("shim")

SAB_VERSION = "4.5.1"
NZB_NS = "http://www.newzbin.com/DTD/2003/nzb"
ISBN_RE = re.compile(r"^(?:97[89]\d{10}|\d{9}[\dXx])$")
SIZE_RE = re.compile(r"^\s*([\d.,]+)\s*([KMGT]?i?B)\s*$", re.I)
SIZE_UNITS = {"b": 1, "kb": 1024, "kib": 1024, "mb": 1024**2, "mib": 1024**2, "gb": 1024**3, "gib": 1024**3, "tb": 1024**4}
# Newznab categories: 7000 Books, 7020 Books/Ebook, 3030 Audio/Audiobook.
AUDIOBOOK_CATS = {"3030"}
# "standard_ebooks", "gutenberg" (public-domain books) and "librivox" (public-domain audiobooks) are
# handled by the shim itself; every other name is a Shelfmark release source, searched only while
# Shelfmark has it enabled and for the kinds of book it supports.
DEFAULT_SOURCES = "standard_ebooks,gutenberg,librivox,direct_download,libgen,audiobookbay"


def split_list(value: str) -> list[str]:
    return [s.strip() for s in value.split(",") if s.strip()]


@dataclass
class Config:
    api_key: str
    shelfmark_url: str
    shelfmark_key: str
    sources: list[str] = field(default_factory=lambda: split_list(DEFAULT_SOURCES))
    gutendex_url: str = "https://gutendex.com"
    # BookOrbit gives one source 20 s in all, and a request with an ISBN spends it on two searches: the
    # ISBN first and, when that finds nothing, title and author. Both must fit, so the ISBN search is cut
    # short (a hit comes quickly or not at all) and the other leaves room for the ISBN's time.
    search_budget: float = 16.0
    isbn_budget: float = 2.5
    data_dir: Path = Path("/data")
    # Where Shelfmark writes books, as Shelfmark sees it, and the same folder as the shim sees it.
    shelfmark_root: str = "/books"
    local_root: Path = Path("/downloads/shelfmark")
    jobs_dir: Path = Path("/downloads/jobs")
    categories: list[str] = field(default_factory=lambda: ["*", "books", "ebooks", "audiobooks", "bookorbit"])
    poll_seconds: float = 10.0
    # A job Shelfmark no longer lists (restart, STATUS_TIMEOUT) fails after this long unseen.
    lost_after: float = 900.0
    max_results: int = 100
    rest_seconds: int = 600

    @classmethod
    def from_env(cls) -> Config:
        env = os.environ
        def need(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise SystemExit(f"{name} is required")
            return value
        return cls(
            api_key=need("SHIM_API_KEY"),
            shelfmark_url=env.get("SHELFMARK_URL", "http://shelfmark:8084").rstrip("/"),
            shelfmark_key=need("SHELFMARK_API_KEY"),
            sources=split_list(env.get("SHIM_SOURCES", DEFAULT_SOURCES)),
            gutendex_url=env.get("SHIM_GUTENDEX_URL", "https://gutendex.com").rstrip("/"),
            search_budget=float(env.get("SHIM_SEARCH_BUDGET", "16")),
            isbn_budget=float(env.get("SHIM_ISBN_BUDGET", "2.5")),
            data_dir=Path(env.get("SHIM_DATA_DIR", "/data")),
            shelfmark_root=env.get("SHIM_SHELFMARK_ROOT", "/books").rstrip("/") or "/",
            local_root=Path(env.get("SHIM_LOCAL_ROOT", "/downloads/shelfmark")),
            jobs_dir=Path(env.get("SHIM_JOBS_DIR", "/downloads/jobs")),
            categories=[c.strip() for c in env.get("SHIM_CATEGORIES", "*,books,ebooks,audiobooks,bookorbit").split(",") if c.strip()],
            poll_seconds=float(env.get("SHIM_POLL_SECONDS", "10")),
            lost_after=float(env.get("SHIM_LOST_AFTER", "900")),
        )


class ShelfmarkError(Exception):
    pass


class Shelfmark:
    """The few Shelfmark API calls the shim needs."""

    def __init__(self, base: str, key: str):
        self.base = base
        self.key = key

    def _call(self, method: str, path: str, body: Any = None, timeout: float = 30.0) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("X-Api-Key", self.key)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read()[:500].decode("utf-8", "replace")
            try:
                detail = json.loads(detail).get("error", detail)
            except (ValueError, AttributeError):
                pass
            raise ShelfmarkError(f"Shelfmark {method} {path.split('?')[0]} answered {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ShelfmarkError(f"Shelfmark unreachable: {e}") from None
        return json.loads(raw) if raw else None

    def search(self, source: str, query: str, content_type: str, timeout: float, browse: bool = True) -> list[dict]:
        """`browse` is whether Shelfmark answers a source-only search for this source (its
        `browse_results_are_releases`: direct_download, libgen). The others only answer a search for a book,
        so they get Shelfmark's "manual" book, whose search text is the query as it stands."""
        if browse:
            params = {"source": source, "query": query, "content_type": content_type}
            if ISBN_RE.match(query):
                params["isbn"] = query
        else:
            if ISBN_RE.match(query):
                return []  # these sources search by words; BookOrbit falls back to title and author itself
            params = {"provider": "manual", "book_id": "shim", "source": source, "content_type": content_type,
                      "manual_query": query}
        result = self._call("GET", "/api/releases?" + urllib.parse.urlencode(params), timeout=timeout)
        return list(result.get("releases") or []) if isinstance(result, dict) else []

    def enabled_sources(self) -> dict[str, dict]:
        """Shelfmark's enabled release sources by name, each as `/api/release-sources` describes it
        (`supported_content_types`, `browse_results_are_releases`)."""
        result = self._call("GET", "/api/release-sources", timeout=10)
        return {s["name"]: s for s in result or [] if isinstance(s, dict) and s.get("enabled") and s.get("name")}

    def queue(self, release: dict) -> Any:
        return self._call("POST", "/api/releases/download", release)

    def status(self) -> dict:
        result = self._call("GET", "/api/status", timeout=15)
        return result if isinstance(result, dict) else {}

    def cancel(self, task_id: str) -> None:
        self._call("DELETE", f"/api/download/{urllib.parse.quote(task_id, safe='')}/cancel")

    def fetch_file(self, task_id: str, dest: Path) -> None:
        req = urllib.request.Request(f"{self.base}/api/localdownload?id={urllib.parse.quote(task_id)}")
        req.add_header("X-Api-Key", self.key)
        with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as out:
            shutil.copyfileobj(resp, out)


GUTENBERG = "gutenberg"
STANDARD_EBOOKS = "standard_ebooks"
LIBRIVOX = "librivox"
USER_AGENT = "bookorbit-shelfmark-shim/0.2 (+https://github.com/im28/umbrel-app-store)"


class Gutenberg:
    """Project Gutenberg (public-domain books): search through Gutendex, download from gutenberg.org."""

    def __init__(self, gutendex_url: str):
        self.base = gutendex_url

    @staticmethod
    def _open(url: str, timeout: float, method: str = "GET"):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
        return urllib.request.urlopen(req, timeout=timeout)

    @staticmethod
    def _author(name: str) -> str:
        # Gutenberg writes "Shelley, Mary Wollstonecraft"; releases elsewhere say "Mary Wollstonecraft Shelley".
        last, sep, first = name.partition(", ")
        return f"{first} {last}".strip() if sep else name.strip()

    def search(self, query: str, content_type: str, timeout: float) -> list[dict]:
        if content_type != "ebook" or ISBN_RE.match(query):
            return []  # Gutenberg has no audiobooks here and no ISBNs
        url = f"{self.base}/books/?" + urllib.parse.urlencode({"search": query, "mime_type": "application/epub"})
        try:
            with self._open(url, timeout) as resp:
                data = json.loads(resp.read())
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            raise ShelfmarkError(f"Gutendex: {e}") from None
        releases = []
        for book in (data.get("results") or [])[:20]:
            formats = book.get("formats") or {}
            epub = next((u for m, u in formats.items() if m.startswith("application/epub")), None)
            if not epub or book.get("copyright") is True:
                continue
            authors = [self._author(a.get("name", "")) for a in book.get("authors") or [] if a.get("name")]
            languages = book.get("languages") or []
            releases.append({
                "source": GUTENBERG,
                "source_id": f"gutenberg:{book['id']}",
                "title": str(book.get("title") or "").split("\n")[0].strip(),
                "format": "epub",
                "language": languages[0] if languages else None,
                "download_url": epub,
                "info_url": f"https://www.gutenberg.org/ebooks/{book['id']}",
                "indexer": "Project Gutenberg",
                "content_type": "ebook",
                "extra": {"author": ", ".join(authors) or None, "language": languages[0] if languages else None},
            })
        _add_sizes(releases)
        return releases

    def download(self, release: dict, dest_dir: Path) -> Path:
        return _download_epub(release, dest_dir)


class StandardEbooks:
    """Standard Ebooks: carefully produced public-domain (CC0) EPUBs. Search is its own web page,
    which is well-formed XHTML with schema.org markup, so it parses as XML."""

    BASE = "https://standardebooks.org"
    _H = "{http://www.w3.org/1999/xhtml}"

    def search(self, query: str, content_type: str, timeout: float) -> list[dict]:
        if content_type != "ebook" or ISBN_RE.match(query):
            return []
        url = f"{self.BASE}/ebooks?" + urllib.parse.urlencode({"query": query, "per-page": "24"})
        try:
            with Gutenberg._open(url, timeout) as resp:
                root = ET.fromstring(resp.read())
        except (urllib.error.URLError, TimeoutError, OSError, ET.ParseError) as e:
            raise ShelfmarkError(f"Standard Ebooks: {e}") from None
        releases = []
        for li in root.iter(f"{self._H}li"):
            path = li.get("about") or ""
            if li.get("typeof") != "schema:Book" or not path.startswith("/ebooks/"):
                continue
            # "not-pd" marks a placeholder for a book that is not public domain yet: nothing to download.
            if "not-pd" in (li.get("class") or "").split():
                continue
            title = next((el.text for el in li.iter(f"{self._H}span") if el.get("property") == "schema:name"), None)
            authors = [
                "".join(span.itertext()).strip()
                for p_el in li.iter(f"{self._H}p") if p_el.get("property") == "schema:author"
                for span in p_el.iter(f"{self._H}span") if span.get("property") == "schema:name"
            ]
            if not title:
                continue
            slug = path[len("/ebooks/"):].strip("/")
            releases.append({
                "source": STANDARD_EBOOKS,
                "source_id": f"se:{slug}",
                "title": title.strip(),
                "format": "epub",
                "language": "en",
                "download_url": f"{self.BASE}{path}/downloads/{slug.replace('/', '_')}.epub?source=download",
                "info_url": f"{self.BASE}{path}",
                "indexer": "Standard Ebooks",
                "content_type": "ebook",
                "extra": {"author": ", ".join(a for a in authors if a) or None, "language": "en"},
            })
        _add_sizes(releases)
        return releases

    def download(self, release: dict, dest_dir: Path) -> Path:
        return _download_epub(release, dest_dir)


def _add_sizes(releases: list[dict]) -> None:
    """Sizes make BookOrbit's scoring trust a release; ask the server for the first few."""
    def head(release: dict) -> None:
        try:
            with Gutenberg._open(release["download_url"], 4, method="HEAD") as resp:
                size = int(resp.headers.get("Content-Length") or 0)
                if size > 0 and "epub" in (resp.headers.get("Content-Type") or "epub"):
                    release["size_bytes"] = size
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            pass
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(head, releases[:8]))


def _book_stem(release: dict) -> str:
    author = extra(release, "author")
    return safe_dir_name(" - ".join(p for p in [author, release.get("title")] if p) or release["source_id"])[:150]


def _fetch(url: str, dest: Path, looks_right: Any, what: str) -> None:
    """Download to `dest` through a .part file; `looks_right(first 16 bytes)` rejects error pages."""
    tmp = dest.with_name(dest.name + ".part")
    with Gutenberg._open(url, 120) as resp, open(tmp, "wb") as out:
        shutil.copyfileobj(resp, out)
    with open(tmp, "rb") as f:
        if not looks_right(f.read(16)):
            tmp.unlink()
            raise OSError(f"the server did not return {what}")
    tmp.replace(dest)


def _download_epub(release: dict, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{_book_stem(release)}.epub"
    # An EPUB is a zip; anything else is an error page.
    _fetch(release["download_url"], dest, lambda head: head[:2] == b"PK", "an EPUB")
    return dest


def _looks_like_audio(head: bytes) -> bool:
    """MP4/M4B ('ftyp' box at offset 4) or MP3 (ID3 tag, or a bare frame sync)."""
    return head[4:8] == b"ftyp" or head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0)


# Internet Archive language codes -> the two-letter codes the other sources use.
IA_LANGUAGES = {"eng": "en", "spa": "es", "ger": "de", "deu": "de", "fre": "fr", "fra": "fr", "ita": "it",
                "dut": "nl", "nld": "nl", "por": "pt", "rus": "ru", "chi": "zh", "zho": "zh", "jpn": "ja",
                "pol": "pl", "swe": "sv", "fin": "fi", "dan": "da", "nor": "no", "gre": "el", "ell": "el",
                "lat": "la", "heb": "he", "hun": "hu", "cze": "cs", "ces": "cs", "tur": "tr", "ara": "ar"}
STOPWORDS = {"a", "an", "and", "at", "by", "for", "from", "in", "of", "on", "or", "the", "to", "with"}
IA_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


class LibriVox:
    """LibriVox: public-domain audiobooks read by volunteers. Every recording is an item in the Internet
    Archive's `librivoxaudio` collection, which has full-text search; the LibriVox API itself only does
    anchored title lookups, and BookOrbit sends one "title author" string.

    A release is one item: its single M4B (one file with chapters) when it has exactly one, otherwise its
    64 kbps MP3 tracks. Long books split their M4B into parts, sometimes at mixed bitrates, while the MP3
    set is complete and in order in every item. BookOrbit imports a folder of tracks as one audiobook."""

    SEARCH = "https://archive.org/advancedsearch.php"
    META = "https://archive.org/metadata/"
    DOWNLOAD = "https://archive.org/download/"

    def __init__(self, max_items: int = 8):
        self.max_items = max_items

    @staticmethod
    def _words(text: str) -> list[str]:
        return [w for w in re.findall(r"[^\W_]+", text.lower()) if w not in STOPWORDS]

    @staticmethod
    def _first(value: Any) -> str:
        if isinstance(value, list):
            value = value[0] if value else ""
        return str(value or "").strip()

    def _json(self, url: str, timeout: float) -> Any:
        with Gutenberg._open(url, timeout) as resp:
            return json.loads(resp.read())

    def search(self, query: str, content_type: str, timeout: float) -> list[dict]:
        if content_type != "audiobook" or ISBN_RE.match(query):
            return []
        words = list(dict.fromkeys(self._words(query)))
        if not words:
            return []
        # First every word in the title or the author; a long title ("Frankenstein or the Modern
        # Prometheus") that a recording shortens finds nothing that way, so then any word of the title
        # (author names alone match hundreds of items), filtered below.
        strict = " AND ".join(f"(title:{w} OR creator:{w})" for w in words)
        loose = "title:(" + " OR ".join(words) + ")"
        docs = []
        for clause in (strict, loose):
            docs = self._pick(self._query(clause, timeout), words)
            if docs:
                break
        meta_timeout = min(timeout, 8.0)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            releases = list(pool.map(lambda d: self._release(d, meta_timeout), docs))
        return [r for r in releases if r]

    def _query(self, clause: str, timeout: float) -> list[dict]:
        params = [("q", f"collection:librivoxaudio AND ({clause})"),
                  *(("fl[]", f) for f in ("identifier", "title", "creator", "language", "downloads")),
                  ("rows", "50"), ("output", "json")]
        try:
            data = self._json(f"{self.SEARCH}?{urllib.parse.urlencode(params)}", timeout)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            raise ShelfmarkError(f"LibriVox: {e}") from None
        return ((data.get("response") or {}).get("docs") or []) if isinstance(data, dict) else []

    def _pick(self, docs: list[dict], words: list[str]) -> list[dict]:
        """Items that carry at least half of the words, one of them in the title; best match first."""
        wanted = set(words)
        need = max(1, -(-len(wanted) // 2))
        scored = []
        for doc in docs:
            title = self._first(doc.get("title"))
            creator = ", ".join(doc["creator"]) if isinstance(doc.get("creator"), list) else self._first(doc.get("creator"))
            hits = len(wanted & set(self._words(f"{title} {creator}")))
            if hits >= need and wanted & set(self._words(title)) and IA_IDENTIFIER_RE.match(str(doc.get("identifier") or "")):
                scored.append((hits, int(doc.get("downloads") or 0), doc))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        return [doc for _, _, doc in scored[: self.max_items]]

    def _files(self, identifier: str, timeout: float) -> tuple[str, list[dict]] | None:
        meta = self._json(self.META + identifier, timeout)
        files = [f for f in (meta.get("files") or []) if isinstance(f, dict) and f.get("name")]
        m4b = [f for f in files if str(f["name"]).lower().endswith(".m4b")]
        if len(m4b) == 1:
            return "m4b", m4b
        mp3 = sorted((f for f in files if f.get("format") == "64Kbps MP3"), key=lambda f: str(f["name"]))
        return ("mp3", mp3) if mp3 else None

    def _release(self, doc: dict, timeout: float) -> dict | None:
        identifier = str(doc["identifier"])
        try:
            found = self._files(identifier, timeout)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, AttributeError):
            return None
        if not found:
            return None
        fmt, files = found
        creator = ", ".join(doc["creator"]) if isinstance(doc.get("creator"), list) else self._first(doc.get("creator"))
        code = self._first(doc.get("language")).lower()
        language = IA_LANGUAGES.get(code, code or None)
        size = 0
        for f in files:
            try:
                size += int(f.get("size") or 0)
            except ValueError:
                pass
        return {
            "source": LIBRIVOX,
            "source_id": f"librivox:{identifier}",
            "title": self._first(doc.get("title")),
            "format": fmt,
            "language": language,
            "size_bytes": size or None,
            "files": [str(f["name"]) for f in files],
            "info_url": f"https://archive.org/details/{identifier}",
            "indexer": "LibriVox",
            "content_type": "audiobook",
            "extra": {"author": creator or None, "language": language},
        }

    def download(self, release: dict, dest_dir: Path) -> Path:
        identifier = str(release["source_id"]).split(":", 1)[1]
        if not IA_IDENTIFIER_RE.match(identifier):
            raise OSError(f"not an Internet Archive identifier: {identifier!r}")
        names = [str(n) for n in release.get("files") or []]
        if not names:
            found = self._files(identifier, 30)
            names = [str(f["name"]) for f in found[1]] if found else []
        if not names:
            raise OSError("this LibriVox item has no MP3 or M4B files")
        dest_dir.mkdir(parents=True, exist_ok=True)
        stem = _book_stem(release)
        for name in names:
            suffix = Path(name).suffix.lower()
            if suffix not in (".mp3", ".m4b"):
                raise OSError(f"unexpected file in the release: {name!r}")
            # One file is named after the book; tracks keep their own (ordered) names.
            target = dest_dir / (f"{stem}{suffix}" if len(names) == 1 else safe_dir_name(Path(name).name))
            url = f"{self.DOWNLOAD}{urllib.parse.quote(identifier)}/{urllib.parse.quote(name)}"
            _fetch(url, target, _looks_like_audio, "an audio file")
        return dest_dir


# --------------------------------------------------------------------------------------------
# Small helpers


def parse_size(release: dict) -> int | None:
    if isinstance(release.get("size_bytes"), int) and release["size_bytes"] > 0:
        return release["size_bytes"]
    m = SIZE_RE.match(str(release.get("size") or ""))
    if not m:
        return None
    try:
        number = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    return int(number * SIZE_UNITS.get(m.group(2).lower(), 1))


def release_id(release: dict) -> str:
    return hashlib.sha256(f"{release.get('source')}\0{release.get('source_id')}".encode()).hexdigest()[:40]


def extra(release: dict, key: str) -> str | None:
    value = (release.get("extra") or {}).get(key)
    if value is None or value == "":
        return None
    return str(value).strip() or None


def safe_dir_name(name: str) -> str:
    cleaned = re.sub(r"[^\w.\- ]", "_", name).strip(" .") or "job"
    return cleaned.encode("utf-8")[:200].decode("utf-8", "ignore")


def link_or_copy(src: Path, dest: Path) -> str:
    try:
        os.link(src, dest)
        return "hardlink"
    except OSError as e:
        if e.errno not in (errno.EXDEV, errno.EPERM, errno.EMLINK, errno.ENOTSUP):
            raise
        shutil.copy2(src, dest)
        return "copy"


# --------------------------------------------------------------------------------------------
# Newznab


def caps_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<caps>"
        '<server version="1.0" title="Shelfmark shim" strapline="Shelfmark behind Newznab"/>'
        '<limits max="100" default="100"/>'
        '<searching><search available="yes" supportedParams="q"/>'
        '<book-search available="yes" supportedParams="q,title,author"/></searching>'
        '<categories><category id="7000" name="Books"><subcat id="7020" name="Ebook"/></category>'
        '<category id="3000" name="Audio"><subcat id="3030" name="Audiobook"/></category></categories>'
        "</caps>"
    )


def newznab_error(code: int, description: str) -> str:
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<error code="{code}" description={quoteattr(description)}/>'


def release_item(release: dict, link: str, category: str) -> str:
    author = extra(release, "author")
    book_title = str(release.get("title") or "").strip()
    fmt = (release.get("format") or "").lower() or None
    language = release.get("language") or extra(release, "language")
    year = extra(release, "year")
    size = parse_size(release)
    display = " - ".join(p for p in [author, book_title] if p)
    if year:
        display += f" ({year})"
    if fmt:
        display += f" [{fmt}]"
    guid = f"shelfmark:{release.get('source')}:{release.get('source_id')}"
    attrs = [("category", category), ("size", size), ("format", fmt), ("author", author), ("booktitle", book_title),
             ("language", language), ("isbn", extra(release, "isbn")), ("files", len(release.get("files") or []) or 1),
             ("year", year)]
    parts = [
        "<item>",
        f"<title>{escape(display)}</title>",
        f'<guid isPermaLink="false">{escape(guid)}</guid>',
        f"<link>{escape(link)}</link>",
        f"<pubDate>{formatdate(usegmt=True)}</pubDate>",
        f"<category>{category}</category>",
    ]
    if release.get("info_url"):
        parts.append(f"<comments>{escape(str(release['info_url']))}</comments>")
    if size:
        parts.append(f"<size>{size}</size>")
        parts.append(f'<enclosure url={quoteattr(link)} length="{size}" type="application/x-nzb"/>')
    else:
        parts.append(f'<enclosure url={quoteattr(link)} type="application/x-nzb"/>')
    for name, value in attrs:
        if value not in (None, ""):
            parts.append(f'<newznab:attr name="{name}" value={quoteattr(str(value))}/>')
    parts.append("</item>")
    return "".join(parts)


def rss(items: list[str]) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">'
        "<channel><title>Shelfmark shim</title>"
        f'<newznab:response offset="0" total="{len(items)}"/>'
        + "".join(items)
        + "</channel></rss>"
    )


def make_nzb(release: dict) -> str:
    payload = base64.b64encode(json.dumps(release, separators=(",", ":")).encode()).decode()
    name = escape(str(release.get("title") or "book"))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<nzb xmlns="{NZB_NS}"><head>'
        f'<meta type="title">{name}</meta>'
        f'<meta type="shelfmark-release">{payload}</meta>'
        "</head>"
        '<file poster="shelfmark-shim" date="0" subject="shelfmark release"><groups><group>alt.binaries.shelfmark</group></groups>'
        "<segments/></file></nzb>"
    )


def read_nzb(data: bytes) -> dict:
    root = ET.fromstring(data)
    for meta in root.iter(f"{{{NZB_NS}}}meta"):
        if meta.get("type") == "shelfmark-release" and meta.text:
            release = json.loads(base64.b64decode(meta.text.strip()))
            if isinstance(release, dict) and release.get("source") and release.get("source_id"):
                return release
    raise ValueError("this NZB was not made by the Shelfmark shim")


# --------------------------------------------------------------------------------------------
# Jobs (the SABnzbd side)


class Jobs:
    """Jobs are kept in one JSON file; there are only ever a handful."""

    def __init__(self, cfg: Config, shelfmark: Shelfmark, local: dict[str, Any]):
        self.cfg = cfg
        self.sm = shelfmark
        self.local = local  # source name -> object with download(release, dest_dir)
        self.path = cfg.data_dir / "jobs.json"
        self.lock = threading.RLock()
        self.jobs: dict[str, dict] = {}
        if self.path.exists():
            self.jobs = json.loads(self.path.read_text())
        # A local download is the shim's own; one that was running when the shim stopped restarts.
        for job in self.jobs.values():
            if job.get("source") in self.local and job["state"] in ("queued", "downloading") and job.get("release"):
                self._start_local(job)

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.jobs, indent=1))
        tmp.replace(self.path)

    def add(self, release: dict, name: str, category: str) -> str:
        task_id = str(release["source_id"])
        with self.lock:
            for job in self.jobs.values():
                if job["name"] == name and job["state"] in ("queued", "downloading"):
                    return job["nzo_id"]
        local = release.get("source") in self.local
        if not local:
            self.sm.queue(release)
        nzo_id = f"SABnzbd_nzo_{uuid.uuid4().hex[:12]}"
        with self.lock:
            self.jobs[nzo_id] = {
                "source": release.get("source"),
                "kind": release.get("content_type"),
                "release": release if local else None,
                "nzo_id": nzo_id,
                "name": name,
                "cat": category,
                "task_id": task_id,
                "title": release.get("title"),
                "size": parse_size(release) or 0,
                "state": "queued",
                "progress": 0.0,
                "storage": None,
                "fail_message": "",
                "added": time.time(),
                "last_seen": time.time(),
                "completed": None,
            }
            self.save()
            job = self.jobs[nzo_id]
        log.info("queued %s (%s) as %s", task_id, release.get("title"), nzo_id)
        if local:
            self._start_local(job)
        return nzo_id

    def _start_local(self, job: dict) -> None:
        threading.Thread(target=self._run_local, args=(job,), daemon=True).start()

    def _run_local(self, job: dict) -> None:
        with self.lock:
            job.update(state="downloading", progress=0.0, last_seen=time.time())
            self.save()
        dest_dir = self.cfg.jobs_dir / safe_dir_name(job["name"])
        try:
            self.local[job["source"]].download(job["release"], dest_dir)
            size = dir_size(dest_dir)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            with self.lock:
                job.update(state="failed", fail_message=f"Download failed: {e}", completed=time.time())
                self.save()
            log.warning("%s %s failed: %s", job["source"], job["task_id"], e)
            return
        with self.lock:
            job.update(state="completed", progress=100.0, storage=str(dest_dir), size=size, completed=time.time())
            self.save()
        log.info("completed %s -> %s (%d bytes)", job["task_id"], dest_dir, size)

    def refresh(self) -> None:
        with self.lock:
            active = {j["task_id"]: j for j in self.jobs.values()
                      if j["state"] in ("queued", "downloading") and j.get("source") not in self.local}
        if not active:
            return
        try:
            status = self.sm.status()
        except ShelfmarkError as e:
            log.warning("status poll failed: %s", e)
            return
        tasks: dict[str, tuple[str, dict]] = {}
        for bucket, entries in status.items():
            if isinstance(entries, dict):
                for task_id, task in entries.items():
                    tasks[str(task_id)] = (bucket, task if isinstance(task, dict) else {})
        now = time.time()
        changed = False
        for task_id, job in active.items():
            found = tasks.get(task_id)
            with self.lock:
                if not found:
                    if now - job["last_seen"] > self.cfg.lost_after:
                        job.update(state="failed", fail_message="Shelfmark no longer lists this download", completed=now)
                        changed = True
                    continue
                bucket, task = found
                job["last_seen"] = now
                if bucket in ("queued", "resolving", "locating"):
                    job["state"], job["sub"] = "queued", bucket
                elif bucket == "downloading":
                    job["state"] = "downloading"
                    job["progress"] = float(task.get("progress") or 0)
                elif bucket == "complete":
                    self._finish(job, task)
                elif bucket in ("error", "cancelled"):
                    job.update(state="failed", completed=now,
                               fail_message=str(task.get("status_message") or f"Shelfmark: {bucket}"))
                changed = True
        if changed:
            with self.lock:
                self.save()

    def _shelfmark_entry(self, job: dict, src_path: str | None) -> Path | None:
        """What Shelfmark produced for this job, as the shim sees it: the file, or, for an audiobook that
        came as several files, their folder. Shelfmark reports only the first file of a book, so a
        file inside a folder of Shelfmark's means the whole folder ("rename and group" and "organize"
        both put one book in its own folder). Ebooks stay single files."""
        if not src_path:
            return None
        rel = os.path.relpath(src_path, self.cfg.shelfmark_root)
        if rel == "." or rel == ".." or rel.startswith("../"):
            return None  # not under the folder the shim shares with Shelfmark
        entry = self.cfg.local_root / rel
        if job.get("kind") == "audiobook" and len(Path(rel).parts) > 1:
            entry = entry.parent
        return entry

    def _collect(self, entry: Path, dest_dir: Path) -> str | None:
        """Hardlink (or copy) a file, or everything in a folder, into the job's folder, then remove
        Shelfmark's copy so only BookOrbit's is left. Returns how it got there, None if nothing was
        there to take or it was already taken."""
        if entry.is_symlink() or not entry.exists():
            return None
        how = None
        if entry.is_file():
            dest = dest_dir / entry.name
            if not dest.exists():
                how = link_or_copy(entry, dest)
        else:
            for src in sorted(entry.rglob("*")):
                if src.is_symlink() or not src.is_file():
                    continue
                dest = dest_dir / src.relative_to(entry)
                if dest.exists():
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                taken = link_or_copy(src, dest)
                how = "copy" if "copy" in (how, taken) else taken
        try:
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            _prune_empty(entry.parent, self.cfg.local_root)
        except OSError:
            pass
        return how

    def _finish(self, job: dict, task: dict) -> None:
        """Move the finished book into the job's own folder. Called with the lock held."""
        dest_dir = self.cfg.jobs_dir / safe_dir_name(job["name"])
        dest_dir.mkdir(parents=True, exist_ok=True)
        src_path = task.get("download_path")
        how = None
        try:
            entry = self._shelfmark_entry(job, src_path)
            if entry is not None:
                how = self._collect(entry, dest_dir)
            if how is None and not any(dest_dir.iterdir()):
                name = Path(src_path).name if src_path else f"{safe_dir_name(job['title'] or 'book')}.epub"
                self.sm.fetch_file(job["task_id"], dest_dir / name)
                how = "fetched"
        except (OSError, urllib.error.URLError) as e:
            job.update(state="failed", fail_message=f"Could not collect the finished file: {e}", completed=time.time())
            return
        size = dir_size(dest_dir)
        if size == 0:
            job.update(state="failed", fail_message="Shelfmark finished but no file was found", completed=time.time())
            return
        job.update(state="completed", progress=100.0, storage=str(dest_dir), size=size, completed=time.time())
        log.info("completed %s -> %s (%s, %d bytes)", job["task_id"], dest_dir, how or "already there", size)

    def delete(self, nzo_id: str, del_files: bool) -> bool:
        with self.lock:
            job = self.jobs.pop(nzo_id, None)
            if job:
                self.save()
        if not job:
            return False
        if job["state"] in ("queued", "downloading") and job.get("source") not in self.local:
            try:
                self.sm.cancel(job["task_id"])
            except ShelfmarkError as e:
                log.warning("cancel %s: %s", job["task_id"], e)
        if del_files and job.get("storage"):
            shutil.rmtree(job["storage"], ignore_errors=True)
        return True

    def snapshot(self) -> list[dict]:
        with self.lock:
            return [dict(j) for j in self.jobs.values()]


def dir_size(folder: Path) -> int:
    return sum(f.stat().st_size for f in folder.rglob("*") if f.is_file() and not f.is_symlink())


def _prune_empty(folder: Path, stop: Path) -> None:
    while folder != stop and stop in folder.parents:
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def queue_slot(job: dict) -> dict:
    mb = job["size"] / 1024 / 1024 if job["size"] else 0
    pct = job["progress"]
    status = {"queued": "Queued", "resolving": "Grabbing", "locating": "Grabbing"}.get(job.get("sub", "queued"), "Queued")
    if job["state"] == "downloading":
        status = "Downloading"
    return {
        "nzo_id": job["nzo_id"],
        "filename": job["name"],
        "cat": job["cat"],
        "status": status,
        "percentage": str(int(pct)),
        "mb": f"{mb:.2f}",
        "mbleft": f"{mb * (1 - pct / 100):.2f}",
        "timeleft": "0:00:00",
        "priority": "Normal",
    }


def history_slot(job: dict) -> dict:
    return {
        "nzo_id": job["nzo_id"],
        "name": job["name"],
        "nzb_name": job["name"] + ".nzb",
        "category": job["cat"],
        "status": "Completed" if job["state"] == "completed" else "Failed",
        "storage": job["storage"] or "",
        "bytes": job["size"],
        "fail_message": job["fail_message"] if job["state"] == "failed" else "",
        "completed": int(job["completed"] or 0),
    }


# --------------------------------------------------------------------------------------------
# HTTP


class Shim:
    def __init__(self, cfg: Config, shelfmark: Shelfmark | None = None, local: dict[str, Any] | None = None):
        self.cfg = cfg
        self.sm = shelfmark or Shelfmark(cfg.shelfmark_url, cfg.shelfmark_key)
        self.local = local if local is not None else {
            STANDARD_EBOOKS: StandardEbooks(), GUTENBERG: Gutenberg(cfg.gutendex_url), LIBRIVOX: LibriVox()}
        self._enabled: tuple[float, dict[str, dict]] = (float("-inf"), {})  # never read yet
        # A public-domain site that failed or ran out of time sits out for a while, so one site being
        # down does not make every search wait for the whole budget.
        self._resting: dict[str, float] = {}
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        (cfg.data_dir / "releases").mkdir(exist_ok=True)
        cfg.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.jobs = Jobs(cfg, self.sm, self.local)
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)

    def key_ok(self, key: str | None) -> bool:
        return bool(key) and hmac.compare_digest(key.encode(), self.cfg.api_key.encode())

    # Newznab -----------------------------------------------------------------
    def search(self, query: str, cats: str, base_url: str) -> str:
        content_type = "audiobook" if set(cats.split(",")) & AUDIOBOOK_CATS else "ebook"
        category = "3030" if content_type == "audiobook" else "7020"
        started = time.monotonic()
        budget = self.cfg.isbn_budget if ISBN_RE.match(query) else self.cfg.search_budget
        futures = {}
        for source in self.active_sources(content_type):
            if source in self.local:
                fut = self.pool.submit(self.local[source].search, query, content_type, budget)
            else:
                # Anything but an explicit "no" is a browse source: that is how Shelfmark worked before it said.
                browse = self._enabled[1].get(source, {}).get("browse_results_are_releases", True)
                fut = self.pool.submit(self.sm.search, source, query, content_type, budget, browse)
            futures[fut] = source
        by_source: dict[str, list[dict]] = {}
        done, pending = concurrent.futures.wait(futures, timeout=budget)
        for fut in done:
            try:
                by_source[futures[fut]] = fut.result()
            except ShelfmarkError as e:
                log.warning("search %s %r: %s", futures[fut], query, e)
                self._rest(futures[fut])
        # In the configured source order, not the order the sources happened to answer in.
        releases = [r for source in self.cfg.sources for r in by_source.get(source, [])]
        for fut in pending:
            log.warning("search %s %r: over the %ss budget, skipped", futures[fut], query, budget)
            self._rest(futures[fut])
        items = []
        seen = set()
        for release in releases[: self.cfg.max_results]:
            if not release.get("source") or not release.get("source_id"):
                continue
            rid = release_id(release)
            if rid in seen:
                continue
            seen.add(rid)
            (self.cfg.data_dir / "releases" / f"{rid}.json").write_text(json.dumps(release))
            link = f"{base_url}/nzb/{rid}?apikey={urllib.parse.quote(self.cfg.api_key)}"
            items.append(release_item(release, link, category))
        log.info("search %r (%s): %d releases in %.1fs", query, content_type, len(items), time.monotonic() - started)
        return rss(items)

    def active_sources(self, content_type: str | None = None) -> list[str]:
        """The configured sources that can answer now: the shim's own (they check the kind of book
        themselves), plus Shelfmark's enabled ones that support `content_type` (all, when None).
        Shelfmark's direct_download ignores the kind it is asked for and always answers with ebooks, so an
        audiobook search must not reach it."""
        wanted = [s for s in self.cfg.sources if s not in self.local]
        if wanted and time.monotonic() - self._enabled[0] > 60:
            try:
                self._enabled = (time.monotonic(), self.sm.enabled_sources())
            except ShelfmarkError as e:
                log.warning("could not read Shelfmark's sources: %s", e)
                self._enabled = (time.monotonic(), {})
        now = time.monotonic()

        shelfmark = self._enabled[1]

        def supports(source: str) -> bool:
            kinds = shelfmark[source].get("supported_content_types")
            return content_type is None or not isinstance(kinds, list) or content_type in kinds

        return [s for s in self.cfg.sources
                if (s in self.local and self._resting.get(s, float("-inf")) <= now)
                or (s in shelfmark and supports(s))]

    def _rest(self, source: str) -> None:
        if source in self.local:
            self._resting[source] = time.monotonic() + self.cfg.rest_seconds
            log.info("%s sits out searches for %ds", source, self.cfg.rest_seconds)

    def nzb(self, rid: str) -> str | None:
        if not re.fullmatch(r"[a-f0-9]{40}", rid):
            return None
        path = self.cfg.data_dir / "releases" / f"{rid}.json"
        if not path.exists():
            return None
        return make_nzb(json.loads(path.read_text()))

    # SABnzbd -----------------------------------------------------------------
    def sab(self, mode: str, params: dict[str, str], files: dict[str, bytes]) -> dict:
        if mode == "version":
            return {"version": SAB_VERSION}
        if mode == "auth":
            return {"auth": "apikey"}
        if mode == "get_config":
            cats = [{"name": c, "order": i, "pp": "", "script": "Default", "dir": "", "priority": -100}
                    for i, c in enumerate(self.cfg.categories)]
            return {"config": {"categories": cats}}
        if mode == "get_cats":
            return {"categories": self.cfg.categories}
        if mode in ("addfile", "addlocalfile"):
            data = next(iter(files.values()), None)
            if not data:
                return {"status": False, "error": "No NZB file in the request"}
            try:
                release = read_nzb(data)
            except (ValueError, ET.ParseError) as e:
                return {"status": False, "error": str(e)}
            name = params.get("nzbname") or str(release.get("title") or "book")
            try:
                nzo_id = self.jobs.add(release, name, params.get("cat") or "*")
            except ShelfmarkError as e:
                return {"status": False, "error": str(e)}
            return {"status": True, "nzo_ids": [nzo_id]}
        if mode in ("queue", "history"):
            if params.get("name") == "delete":
                ids = [v for v in params.get("value", "").split(",") if v]
                removed = [i for i in ids if self.jobs.delete(i, params.get("del_files") == "1")]
                return {"status": True, "nzo_ids": removed}
            self.jobs.refresh()
            jobs = self.jobs.snapshot()
            if mode == "queue":
                slots = [queue_slot(j) for j in jobs if j["state"] in ("queued", "downloading")]
                return {"queue": {"status": "Downloading" if slots else "Idle", "paused": False,
                                  "noofslots": len(slots), "noofslots_total": len(slots), "slots": slots}}
            slots = [history_slot(j) for j in sorted(jobs, key=lambda j: -(j["completed"] or 0))
                     if j["state"] in ("completed", "failed")]
            return {"history": {"noofslots": len(slots), "slots": slots}}
        if mode == "fullstatus":
            return {"status": {"version": SAB_VERSION}}
        return {"status": False, "error": f"mode {mode} is not supported"}

    def poll_forever(self) -> None:
        while True:
            try:
                self.jobs.refresh()
            except Exception:  # noqa: BLE001 - a poller that dies stalls every request
                log.exception("poll failed")
            time.sleep(self.cfg.poll_seconds)


def parse_multipart(content_type: str, body: bytes) -> dict[str, bytes]:
    message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body
    )
    files: dict[str, bytes] = {}
    if not message.is_multipart():
        return files
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition") or "file"
        files[name] = part.get_payload(decode=True) or b""
    return files


def make_handler(shim: Shim) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "shelfmark-shim/0.1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # requests carry the API key
            log.debug("%s %s", self.command, self.path.split("?")[0])

        def _send(self, status: int, body: str | bytes, ctype: str) -> None:
            data = body.encode() if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _json(self, obj: Any, status: int = 200) -> None:
            self._send(status, json.dumps(obj), "application/json")

        def _base_url(self) -> str:
            host = self.headers.get("Host") or f"{self.server.server_address[0]}:{self.server.server_address[1]}"
            return f"http://{host}"

        def do_GET(self) -> None:
            self._handle({}, b"")

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            ctype = self.headers.get("Content-Type", "")
            files: dict[str, bytes] = {}
            form: dict[str, str] = {}
            if ctype.startswith("multipart/form-data"):
                files = parse_multipart(ctype, body)
            elif ctype.startswith("application/x-www-form-urlencoded"):
                form = dict(urllib.parse.parse_qsl(body.decode()))
            self._handle(form, files)

        def _handle(self, form: dict[str, str], files: Any) -> None:
            url = urllib.parse.urlsplit(self.path)
            params = dict(urllib.parse.parse_qsl(url.query))
            params.update(form)
            path = url.path.rstrip("/")
            if path in ("", "/health"):
                return self._send(200, "ok\n", "text/plain")
            if not shim.key_ok(params.get("apikey") or params.get("ma_apikey")):
                if "mode" in params:
                    return self._json({"status": False, "error": "API Key Incorrect"}, 403)
                return self._send(401, newznab_error(100, "Incorrect user credentials"), "application/xml")
            try:
                if path.startswith("/nzb/"):
                    nzb = shim.nzb(path[len("/nzb/"):])
                    if nzb is None:
                        return self._send(404, newznab_error(300, "No such release"), "application/xml")
                    return self._send(200, nzb, "application/x-nzb")
                if path != "/api":
                    return self._send(404, "not found\n", "text/plain")
                if "mode" in params:
                    return self._json(shim.sab(params["mode"], params, files if isinstance(files, dict) else {}))
                t = params.get("t", "")
                if t == "caps":
                    return self._send(200, caps_xml(), "application/xml")
                if t in ("search", "book"):
                    query = params.get("q") or " ".join(p for p in [params.get("title"), params.get("author")] if p)
                    if not query.strip():
                        return self._send(200, rss([]), "application/rss+xml")
                    return self._send(200, shim.search(query.strip(), params.get("cat", ""), self._base_url()),
                                      "application/rss+xml")
                return self._send(200, newznab_error(202, f"No such function ({t})"), "application/xml")
            except Exception as e:  # noqa: BLE001
                log.exception("request failed")
                if "mode" in params:
                    return self._json({"status": False, "error": str(e)}, 500)
                return self._send(500, newznab_error(900, str(e)), "application/xml")

    return Handler


def main() -> None:
    logging.basicConfig(level=os.environ.get("SHIM_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config.from_env()
    shim = Shim(cfg)
    threading.Thread(target=shim.poll_forever, daemon=True).start()
    port = int(os.environ.get("SHIM_PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(shim))
    log.info("listening on :%d, sources %s, Shelfmark %s", port, ",".join(cfg.sources), cfg.shelfmark_url)
    server.serve_forever()


if __name__ == "__main__":
    main()
