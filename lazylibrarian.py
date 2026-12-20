import logging
import re
import threading
import time
import unicodedata
from typing import Optional

import requests

logger = logging.getLogger(__name__)

# getAllBooks returns the whole library (~41 MB), so it is cached per server.
LIBRARY_TTL = 120
_library_cache: dict = {}
_library_lock = threading.Lock()

# Subtitle / series separators: "Title: Subtitle", "Title - Subtitle", "Title (Series, #1)"
_SUBTITLE_SPLIT = re.compile(r"\s*(?::|\s[-–—]\s|\(|\[|—)")

OWNED_STATUSES = ("Have", "Open")


def _norm(text: str) -> str:
    """Lowercase ASCII words only: punctuation, accents and case are ignored."""
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    text = text.lower().replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _main_title(text: str) -> str:
    """Title without subtitle or series part."""
    return _norm(_SUBTITLE_SPLIT.split((text or "").strip(), 1)[0])


def _author_key(name: str) -> str:
    """Order-independent author key; runs of initials are joined ("J. R. R." -> "jrr")."""
    merged, run = [], []

    def flush():
        if len(run) >= 2:
            merged.append("".join(run))
        else:
            merged.extend(run)
        run.clear()

    for tok in _norm(name).split():
        if len(tok) == 1:
            run.append(tok)
        else:
            flush()
            merged.append(tok)
    flush()
    return " ".join(sorted(merged))


def _title_matches(requested: str, candidate: str) -> bool:
    req_full, req_main = _norm(requested), _main_title(requested)
    cand_full, cand_main = _norm(candidate), _main_title(candidate)
    if not req_full or not cand_full:
        return False
    return req_full in (cand_full, cand_main) or cand_full in (req_full, req_main)


def pick_match(candidates: list, title: str, author: str) -> Optional[dict]:
    """The one candidate to preselect: author and title must match, most ratings wins.

    Returns None when nothing matches; the user must then choose a book by hand.
    """
    want_author = _author_key(author)
    if not want_author:
        return None
    matches = [
        c for c in candidates
        if _author_key(c.get("authorname", "")) == want_author
        and _title_matches(title, c.get("bookname", ""))
    ]
    if not matches:
        return None
    return max(matches, key=lambda c: float(c.get("bookrate_count") or 0))


class LazyLibrarianClient:
    """Client for interacting with a LazyLibrarian instance.

    `kind` is the library this server serves: "ebook" or "audiobook".
    Ownership and queueing use the matching status field (Status / AudioStatus).
    """

    def __init__(self, base_url: str, api_key: str, kind: str = "ebook"):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.kind = "audiobook" if kind == "audiobook" else "ebook"
        self.session = requests.Session()
        self._cache_key = (self.base_url, api_key)

    def _get(self, cmd: str, timeout: int = 15, **params) -> dict | list | str:
        """Make a GET request to the LazyLibrarian API."""
        query = {"apikey": self.api_key, "cmd": cmd}
        query.update(params)
        resp = self.session.get(f"{self.base_url}/api", params=query, timeout=timeout)
        resp.raise_for_status()
        try:
            return resp.json()
        except (ValueError, requests.exceptions.JSONDecodeError):
            return resp.text.strip()

    def test_connection(self) -> dict:
        """Test connection to the LazyLibrarian instance."""
        result = self._get("getVersion")
        if isinstance(result, str):
            return {"version": result}
        if isinstance(result, list) and result:
            return result[0] if isinstance(result[0], dict) else {"version": str(result[0])}
        if isinstance(result, dict):
            return result
        return {"version": "unknown"}

    def search_books(self, query: str) -> list:
        """Search for books by name using findBook."""
        result = self._get("findBook", name=query)
        if not isinstance(result, list):
            return []
        return [
            {
                "title": b.get("bookname", "Unknown"),
                "author": {
                    "authorName": b.get("authorname", "Unknown"),
                    "foreignAuthorId": b.get("authorid", ""),
                },
                "foreignBookId": b.get("bookid", ""),
                "foreignEditionId": b.get("bookisbn", ""),
                "overview": b.get("bookdesc", ""),
                "releaseDate": b.get("bookdate", ""),
                "ratings": {"value": float(b.get("bookrate", 0))} if b.get("bookrate") else {},
            }
            for b in result
        ]

    def lookup_by_isbn(self, isbn: str) -> list:
        """Look up a book by ISBN using searchItem."""
        result = self._get("searchItem", item=isbn)
        if not isinstance(result, list):
            return []
        return [
            {
                "title": b.get("bookname", "Unknown"),
                "author": {
                    "authorName": b.get("authorname", "Unknown"),
                    "foreignAuthorId": b.get("authorid", ""),
                },
                "foreignBookId": b.get("bookid", ""),
                "foreignEditionId": b.get("bookisbn", ""),
                "overview": b.get("bookdesc", ""),
                "releaseDate": b.get("bookdate", ""),
            }
            for b in result
        ]

    def lookup_author(self, name: str) -> list:
        """Look up an author by name using findAuthor."""
        result = self._get("findAuthor", name=name)
        if not isinstance(result, list):
            return []
        return [
            {
                "authorName": a.get("authorname", "Unknown"),
                "foreignAuthorId": a.get("authorid", ""),
            }
            for a in result
        ]

    def get_quality_profiles(self) -> list:
        """Return a synthetic quality profile since LazyLibrarian doesn't have them."""
        return [{"id": 1, "name": "Default"}]

    def get_root_folders(self) -> list:
        """Return a synthetic root folder since LazyLibrarian manages its own paths."""
        return [{"path": "/books"}]

    # ─── Library snapshot ───

    def _status_of(self, row: dict) -> str:
        return row["audiostatus"] if self.kind == "audiobook" else row["status"]

    def _snapshot(self) -> dict:
        """Compact library rows keyed by BookID. Cached for LIBRARY_TTL seconds."""
        with _library_lock:
            entry = _library_cache.get(self._cache_key)
            if entry and time.time() - entry["fetched"] < LIBRARY_TTL:
                return entry["rows"]
            raw = self._get("getAllBooks", timeout=180)
            if not isinstance(raw, list):
                raise ValueError(f"LazyLibrarian getAllBooks failed: {str(raw)[:200]}")
            rows = {
                str(b.get("BookID", "")): {
                    "bookid": str(b.get("BookID", "")),
                    "bookname": b.get("BookName") or "",
                    "authorname": b.get("AuthorName") or "",
                    "bookisbn": b.get("BookIsbn") or "",
                    "status": b.get("Status") or "",
                    "audiostatus": b.get("AudioStatus") or "",
                }
                for b in raw
            }
            _library_cache[self._cache_key] = {"fetched": time.time(), "rows": rows}
            return rows

    def _drop_snapshot(self):
        with _library_lock:
            _library_cache.pop(self._cache_key, None)

    def _owned(self, row: Optional[dict]) -> bool:
        return bool(row) and self._status_of(row) in OWNED_STATUSES

    def get_books(self) -> list:
        """Books this server already has (for availability badges), as flat dicts."""
        return [
            {
                "bookid": row["bookid"],
                "bookname": row["bookname"],
                "authorname": row["authorname"],
                "bookisbn": row["bookisbn"],
            }
            for row in self._snapshot().values()
            if self._owned(row)
        ]

    def _state_of(self, row: dict) -> dict:
        status = self._status_of(row)
        if status in OWNED_STATUSES:
            return {"state": "completed", "reason": None}
        if status == "Snatched":
            return {"state": "downloading", "reason": None}
        if status == "Wanted":
            return {"state": "searching", "reason": None}
        if status == "Skipped":
            return {"state": "error", "reason": "Not queued in LazyLibrarian (status Skipped). Retry to pick the match again."}
        if status == "Ignored":
            return {"state": "error", "reason": "Ignored in LazyLibrarian. Un-ignore it there or Retry with another match."}
        return {"state": "error", "reason": f"Unexpected LazyLibrarian status '{status or '(none)'}'."}

    def request_state(self, book_id: str, title: str = "", author: str = "") -> dict:
        """Map LazyLibrarian's status for this book and kind to a request state.

        If the bookid is no longer in LazyLibrarian, the same book owned under another
        id (matched by title and author against owned rows of this kind) counts as completed.
        """
        rows = self._snapshot()
        row = rows.get(str(book_id))
        if row is not None:
            return self._state_of(row)
        owned = [
            {"bookid": r["bookid"], "bookname": r["bookname"], "authorname": r["authorname"]}
            for r in rows.values() if self._owned(r)
        ]
        if pick_match(owned, title, author):
            return {"state": "completed", "reason": None}
        return {"state": "error", "reason": "Book is not in LazyLibrarian. Retry to pick the match again."}

    # ─── Search and matching ───

    def find_books(self, title: str, author: str) -> list:
        """Candidates from LazyLibrarian findBook (Goodreads/Google search)."""
        result = self._get("findBook", timeout=90, name=f"{title} {author}".strip())
        if not isinstance(result, list):
            raise ValueError(f"LazyLibrarian search failed: {str(result)[:200]}")
        return [c for c in result if isinstance(c, dict) and c.get("bookid")]

    def candidates_for(self, title: str, author: str) -> tuple[list, Optional[str]]:
        """All findBook candidates with ownership, plus the preselected bookid (or None)."""
        raw = self.find_books(title, author)
        rows = self._snapshot()
        chosen = pick_match(raw, title, author)
        chosen_id = str(chosen["bookid"]) if chosen else None
        candidates = []
        for c in raw:
            bid = str(c["bookid"])
            year = str(c.get("bookdate") or "")[:4]
            candidates.append({
                "bookid": bid,
                "title": c.get("bookname", ""),
                "author": c.get("authorname", ""),
                "year": year if year.isdigit() and year != "0000" else "",
                "rating": float(c.get("bookrate") or 0),
                "ratings_count": int(float(c.get("bookrate_count") or 0)),
                "link": c.get("booklink", ""),
                "cover": c.get("bookimg", ""),
                "isbn": c.get("bookisbn", ""),
                "owned": self._owned(rows.get(bid)),
                "preselected": bid == chosen_id,
            })
        return candidates, chosen_id

    # ─── Requests ───

    def request_book(self, title: str, author: str, book_id: str = "") -> dict:
        """Add the book to LazyLibrarian and queue it for search.

        The chosen bookid is used as given. Without one, the matching rules decide.
        Nothing falls back to the first search hit. Any refused step raises ValueError.
        """
        book_id = str(book_id or "").strip()
        if book_id:
            if not book_id.isdigit():
                raise ValueError(f"Invalid LazyLibrarian book id '{book_id}'")
        else:
            chosen = pick_match(self.find_books(title, author), title, author)
            if not chosen:
                raise ValueError(
                    f"No good LazyLibrarian match for '{title}' by {author}. "
                    "Choose a book from the list or cancel."
                )
            book_id = str(chosen["bookid"])

        kind_param = "AudioBook" if self.kind == "audiobook" else "eBook"
        logger.info("Requesting '%s' (%s) as LazyLibrarian book %s", title, self.kind, book_id)

        # addBook on a book LazyLibrarian already has overwrites its Status and
        # AudioStatus with the new-book defaults, so it is only called for new ids.
        self._drop_snapshot()
        row = self._snapshot().get(book_id)
        if row is None:
            # wait=1: without it addBook runs in a thread and queueBook answers "Invalid id"
            added = self._get("addBook", timeout=90, id=book_id, wait=1)
            self._drop_snapshot()
            if added is False or (isinstance(added, str) and added.strip() not in ("", "OK")):
                raise ValueError(f"LazyLibrarian could not add book {book_id}: {str(added)[:200]}")
            row = self._snapshot().get(book_id)
            if row is None:
                raise ValueError(f"LazyLibrarian does not have book {book_id} after adding it")

        state = self._state_of(row)
        if state["state"] in ("completed", "downloading"):
            return {"id": book_id, "title": title, "state": state["state"]}

        queued = self._get("queueBook", id=book_id, type=kind_param)
        self._drop_snapshot()
        if queued != "OK":
            raise ValueError(f"LazyLibrarian queueBook failed: {str(queued)[:200]}")

        searched = self._get("searchBook", id=book_id, type=kind_param)
        if searched not in (None, "", "OK", True):
            raise ValueError(f"LazyLibrarian searchBook failed: {str(searched)[:200]}")

        return {"id": book_id, "title": title, "state": "searching"}
