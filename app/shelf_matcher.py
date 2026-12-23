"""Pure in-process shelf-book matcher shared by journal and Notebook importers.

Has zero database, SQLite, FastAPI, Starlette, or router dependencies.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any


def norm_title(s: str | None) -> str:
    """Fold titles for matching: strip parentheticals, punctuation, and case."""
    return re.sub(r"[^a-z0-9]+", " ", re.sub(r"\([^)]*\)", "", s or "").lower()).strip()


def clean_isbn(raw: str | None) -> str:
    """Strip formatting chars and return uppercase ISBN-10/ISBN-13, else ''."""
    if not raw:
        return ""
    cleaned = re.sub(r"[^0-9Xx]", "", str(raw)).upper()
    return cleaned if len(cleaned) in (10, 13) else ""


def isbn13_to_10(isbn13: str) -> str | None:
    """Convert a 978-prefixed ISBN-13 string to ISBN-10 using the mod-11 check digit."""
    if len(isbn13) != 13 or not isbn13.startswith("978") or not isbn13[:12].isdigit():
        return None
    core = isbn13[3:12]
    total = sum((10 - i) * int(ch) for i, ch in enumerate(core))
    rem = (11 - (total % 11)) % 11
    chk = "X" if rem == 10 else str(rem)
    return core + chk


def isbn_keys(raw: str | None) -> list[str]:
    """Return canonical ISBN lookup keys (including ISBN-10 form for 978* ISBN-13)."""
    c = clean_isbn(raw)
    if not c:
        return []
    keys = [c]
    if len(c) == 13:
        c10 = isbn13_to_10(c)
        if c10:
            keys.append(c10)
    return keys


def norm_author_variants(authors: str | None) -> list[str]:
    """Return normalized primary-author forms (handles 'First Last' and 'Last, First')."""
    raw = (authors or "").strip()
    if not raw:
        return []
    parts = [p.strip() for p in re.split(r"[;,&]", raw) if p.strip()]
    variants: list[str] = []
    if parts:
        first = re.sub(r"[^a-z0-9]+", " ", parts[0].lower()).strip()
        if first:
            variants.append(first)
            words = sorted(first.split())
            if words:
                variants.append(" ".join(words))
    # Handle "Last, First" stored as a single author in Goodreads/Calibre/Kindle
    if len(parts) == 2 and "," in raw and ";" not in raw and "&" not in raw:
        combined = re.sub(r"[^a-z0-9]+", " ", f"{parts[1]} {parts[0]}".lower()).strip()
        if combined and combined not in variants:
            variants.append(combined)
            variants.append(" ".join(sorted(combined.split())))
    return list(dict.fromkeys(variants))


def author_tokens(raw: str | None) -> set[str]:
    """Return lowercase alphanumeric author tokens of length >= 2."""
    return {t for t in re.findall(r"[a-z0-9]+", (raw or "").lower()) if len(t) >= 2}


@dataclass(frozen=True)
class ShelfIndex:
    """In-memory lookup index over a sequence of shelf book mappings."""

    by_isbn: dict[str, Any]
    by_title_author: dict[tuple[str, str], Any]
    by_title: dict[str, list[Any]]


def build_shelf_index(books: Iterable[Mapping[str, Any]]) -> ShelfIndex:
    """Build an in-memory ShelfIndex returning matched book mappings verbatim."""
    by_isbn: dict[str, Any] = {}
    by_ta: dict[tuple[str, str], Any] = {}
    by_title: dict[str, list[Any]] = {}
    for b in books:
        for k in isbn_keys(b.get("isbn")):
            by_isbn.setdefault(k, b)
        nt = b.get("norm_title") or norm_title(b.get("title") or "")
        if nt:
            by_title.setdefault(nt, []).append(b)
            for av in norm_author_variants(b.get("authors") or ""):
                by_ta.setdefault((nt, av), b)
    return ShelfIndex(by_isbn=by_isbn, by_title_author=by_ta, by_title=by_title)


def match_book(
    index: ShelfIndex,
    *,
    isbns: str | Iterable[str | None] | None = None,
    title: str = "",
    authors: str = "",
) -> Any | None:
    """Match an imported book against a ShelfIndex.

    Precedence:
      1. Exact ISBN key match (with 978* ISBN-13 -> ISBN-10 conversion).
      2. Normalized title + primary-author variant (including 'Last, First' inversion).
      3. Normalized title + author token overlap (tokens of length >= 2).
      4. Unique-title fallback ONLY when imported authors is blank.
    Ambiguous titles (>1 hit with no author match) and mismatched non-empty
    authors always return None.
    """
    if isinstance(isbns, str):
        raw_isbns: Iterable[str | None] = (isbns,)
    elif isbns is None:
        raw_isbns = ()
    else:
        raw_isbns = isbns

    for raw_isbn in raw_isbns:
        for k in isbn_keys(raw_isbn):
            if k in index.by_isbn:
                return index.by_isbn[k]

    nt = norm_title(title)
    if not nt:
        return None
    title_hits = index.by_title.get(nt)
    if not title_hits:
        return None

    for av in norm_author_variants(authors):
        hit = index.by_title_author.get((nt, av))
        if hit is not None:
            return hit

    atoks = author_tokens(authors)
    if atoks:
        for b in title_hits:
            if atoks & author_tokens(b.get("authors")):
                return b
        return None

    if not (authors or "").strip() and len(title_hits) == 1:
        return title_hits[0]
    return None
