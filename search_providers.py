"""Book search providers: Hardcover, Goodreads and Open Library.

Each ``search_*`` function returns a list of books in Libreseerr's book schema
(id, title, authors, publishedDate, description, pageCount, categories,
isbn_13, isbn_10, cover, language) plus a ``source`` key. They raise on network
or HTTP errors; ``search_all`` catches and logs those so one provider being
down never breaks search.
"""

import logging
import os
import re

import requests

logger = logging.getLogger(__name__)

TIMEOUT = 10
MAX_RESULTS = 20
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

GOODREADS_URL = "https://www.goodreads.com/book/auto_complete"
HARDCOVER_URL = "https://api.hardcover.app/v1/graphql"
OPENLIBRARY_URL = "https://openlibrary.org/search.json"

# Hardcover's `search` query returns a Typesense result blob under `results`.
HARDCOVER_QUERY = """
query Search($q: String!) {
  search(query: $q, query_type: "Book", per_page: 20, page: 1) {
    results
  }
}
"""

DEFAULT_SEARCH_CONFIG = {
    "hardcover_token": "",
    "goodreads": True,
    "hardcover": True,
    "openlibrary": True,
}


def _blank_book(source):
    return {
        "id": "",
        "title": "Unknown",
        "authors": [],
        "publishedDate": "",
        "description": "",
        "pageCount": 0,
        "categories": [],
        "isbn_13": "",
        "isbn_10": "",
        "cover": "",
        "language": "en",
        "source": source,
    }


def _split_isbns(isbns):
    isbns = [str(i) for i in (isbns or []) if i]
    isbn_13 = next((i for i in isbns if len(i) == 13), "")
    isbn_10 = next((i for i in isbns if len(i) == 10), "")
    if not isbn_13 and not isbn_10 and isbns:
        isbn_13 = isbns[0]
    return isbn_13, isbn_10


# ─── Open Library ───

def normalize_ol_doc(doc):
    """Normalize a single Open Library search.json doc to our book schema."""
    isbn_13, isbn_10 = _split_isbns(doc.get("isbn", []))

    cover_i = doc.get("cover_i")
    cover = f"https://covers.openlibrary.org/b/id/{cover_i}-M.jpg" if cover_i else ""

    ol_key = doc.get("key", "")
    ol_id = ol_key.split("/")[-1] if ol_key else ""

    year = doc.get("first_publish_year")
    published_date = str(year) if year else ""

    return {
        "id": ol_id,
        "title": doc.get("title", "Unknown"),
        "authors": doc.get("author_name", []),
        "publishedDate": published_date,
        "description": "",
        "pageCount": doc.get("number_of_pages_median", 0),
        "categories": doc.get("subject", [])[:5] if doc.get("subject") else [],
        "isbn_13": isbn_13,
        "isbn_10": isbn_10,
        "cover": cover,
        "language": (doc.get("language", ["en"])[0]
                     if doc.get("language") else "en"),
    }


def search_openlibrary(q):
    resp = requests.get(OPENLIBRARY_URL, params={"q": q, "limit": MAX_RESULTS},
                        headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
    resp.raise_for_status()
    books = []
    for doc in resp.json().get("docs", []):
        book = normalize_ol_doc(doc)
        book["source"] = "openlibrary"
        books.append(book)
    return books


# ─── Goodreads ───

def _goodreads_cover(url):
    # Auto-complete returns 75px thumbnails (..._SY75_.jpg); ask for a bigger one.
    return re.sub(r"\._S[XY]\d+_", "._SY475_", url or "")


def search_goodreads(q):
    """Unauthenticated Goodreads auto-complete endpoint (returns a JSON list)."""
    resp = requests.get(GOODREADS_URL, params={"format": "json", "q": q},
                        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                        timeout=TIMEOUT)
    resp.raise_for_status()
    items = resp.json()
    if not isinstance(items, list):
        return []
    books = []
    for item in items:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        author = item.get("author") or {}
        name = re.sub(r"\s+", " ", author.get("name") or "").strip()
        book = _blank_book("goodreads")
        book.update({
            "id": str(item.get("bookId") or item.get("workId") or ""),
            "title": item.get("title") or item.get("bookTitleBare"),
            "authors": [name] if name else [],
            "pageCount": item.get("numPages") or 0,
            "cover": _goodreads_cover(item.get("imageUrl")),
        })
        books.append(book)
    return books[:MAX_RESULTS]


# ─── Hardcover ───

def clean_token(token):
    token = (token or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def _hardcover_hits(payload):
    """Pull the hits list out of the GraphQL response, tolerating `results`
    being either an object or a JSON-encoded string."""
    import json
    results = ((payload.get("data") or {}).get("search") or {}).get("results")
    if isinstance(results, str):
        results = json.loads(results)
    if not isinstance(results, dict):
        return []
    return results.get("hits") or []


def search_hardcover(q, token):
    token = clean_token(token)
    if not token:
        return []
    resp = requests.post(
        HARDCOVER_URL,
        json={"query": HARDCOVER_QUERY, "variables": {"q": q}},
        headers={"authorization": f"Bearer {token}", "User-Agent": USER_AGENT,
                 "Content-Type": "application/json"},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("errors"):
        raise RuntimeError("Hardcover API error: %s" % payload["errors"][0].get("message", "unknown"))

    books = []
    for hit in _hardcover_hits(payload):
        doc = (hit or {}).get("document") or {}
        if not doc.get("title"):
            continue
        isbn_13, isbn_10 = _split_isbns(doc.get("isbns"))
        image = doc.get("image")
        cover = image.get("url", "") if isinstance(image, dict) else (image or "")
        authors = doc.get("author_names") or []
        if isinstance(authors, str):
            authors = [authors]
        year = doc.get("release_year")
        genres = doc.get("genres") or []
        book = _blank_book("hardcover")
        book.update({
            "id": str(doc.get("slug") or doc.get("id") or ""),
            "title": doc["title"],
            "authors": authors,
            "publishedDate": str(year) if year else "",
            "description": doc.get("description") or "",
            "pageCount": doc.get("pages") or 0,
            "categories": genres[:5] if isinstance(genres, list) else [],
            "isbn_13": isbn_13,
            "isbn_10": isbn_10,
            "cover": cover or "",
        })
        books.append(book)
    return books[:MAX_RESULTS]


# ─── Config / merging ───

def resolve_search_config(cfg):
    """Merge stored config with defaults; HARDCOVER_TOKEN env is a fallback."""
    merged = dict(DEFAULT_SEARCH_CONFIG)
    merged.update(cfg or {})
    if not (merged.get("hardcover_token") or "").strip():
        merged["hardcover_token"] = os.environ.get("HARDCOVER_TOKEN", "")
    return merged


def _norm_title(title):
    t = re.sub(r"[^\w\s]", "", (title or "").lower())
    t = re.sub(r"^(the|a|an)\s+", "", t.strip())
    return re.sub(r"\s+", " ", t).strip()


def _dedupe_key(book):
    authors = book.get("authors") or []
    first = re.sub(r"[^\w\s]", "", (authors[0] if authors else "").lower())
    return _norm_title(book.get("title")), re.sub(r"\s+", " ", first).strip()


def merge_results(result_lists, limit=MAX_RESULTS):
    """Merge lists in priority order, de-duplicating and back-filling gaps."""
    merged, index = [], {}
    for books in result_lists:
        for book in books:
            key = _dedupe_key(book)
            if key in index:
                existing = index[key]
                for field in ("isbn_13", "isbn_10", "cover"):
                    if not existing.get(field) and book.get(field):
                        existing[field] = book[field]
                continue
            index[key] = book
            merged.append(book)
    return merged[:limit]


def _run_providers(q, cfg):
    token = clean_token(cfg.get("hardcover_token"))
    providers = []
    if cfg.get("hardcover") and token:
        providers.append(("hardcover", lambda: search_hardcover(q, token)))
    if cfg.get("goodreads"):
        providers.append(("goodreads", lambda: search_goodreads(q)))
    # Open Library is the lowest-priority fallback; it also runs whenever no
    # other provider is enabled so search can never end up with zero sources.
    if cfg.get("openlibrary") or not providers:
        providers.append(("openlibrary", lambda: search_openlibrary(q)))

    lists = []
    for name, fn in providers:
        try:
            lists.append(fn())
        except Exception as e:  # one provider failing must not break search
            logger.warning("Search provider %s failed: %s", name, e)
    return merge_results(lists)


def search_all(q, search_cfg=None):
    cfg = resolve_search_config(search_cfg)
    results = _run_providers(q, cfg)
    if not results:
        stripped = re.sub(r"^(the|a|an)\s+", "", q.strip(), flags=re.IGNORECASE)
        if stripped and stripped != q.strip():
            results = _run_providers(stripped, cfg)
    return results
