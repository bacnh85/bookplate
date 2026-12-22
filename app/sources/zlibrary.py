"""Z-Library source adapter wrapping app/zlib_client.py and app/zlib_accounts.py."""
from __future__ import annotations

import re

from .. import settings, zlib_accounts
from ..zlib_client import ZlibConfigError, ZlibUnavailable, with_account, zlib
from . import BookSource, SourceConfigError, SourceUnavailable, matches_language


class ZLibrarySource(BookSource):
    id = "zlibrary"
    label = "Z-Library"
    badge = "z-lib"
    book_source_tag = "zlibrary"
    has_quota = True

    def __init__(self) -> None:
        self._search_fn = None

    def set_search_fn(self, fn) -> None:
        """Optional hook injected by main.py to reuse the account-pool helper."""
        self._search_fn = fn

    @property
    def enabled(self) -> bool:
        return bool(zlib_accounts.configured())

    def status_summary(self) -> str:
        if not self.enabled:
            return "Not configured"
        domain = settings.get("zlib.domain", "").strip()
        return f"Connected · {domain}" if domain else "Connected"

    def validate_id(self, book_id: str) -> str:
        bid = str(book_id or "").strip()
        if not bid or bid.startswith("-") or re.search(r"[\s\x00-\x1f]", bid):
            raise ValueError("invalid z-lib book id")
        return bid

    async def _default_search_page(self, q: str, count: int, page: int, ext: str) -> dict:
        enabled = zlib_accounts.enabled_accounts()
        if not enabled:
            return await zlib.search_page(q, count=count, page=page, ext=ext)
        a = enabled[0]
        ctx = {
            "id": a["id"],
            "dir": str(zlib_accounts.account_dir(a["id"])),
            "domain": a.get("domain") or "",
            "creds": (a.get("email") or "", a.get("password") or ""),
        }
        async with zlib_accounts.POOL_LOCK:
            return await with_account(ctx, zlib.search_page, q, count=count, page=page, ext=ext)

    async def search_page(
        self,
        q: str,
        count: int = 20,
        page: int = 1,
        ext: str = "",
        lang: str = "",
    ) -> dict:
        try:
            if self._search_fn is not None:
                res = await self._search_fn(q, page=page, ext=ext, count=count)
            else:
                res = await self._default_search_page(q, count=count, page=page, ext=ext)
        except ZlibConfigError as e:
            raise SourceConfigError(str(e)) from e
        except ZlibUnavailable as e:
            raise SourceUnavailable(str(e)) from e

        rows = []
        for r in res.get("results") or []:
            row = dict(r)
            row["source"] = self.id
            if lang and not matches_language(str(row.get("language") or ""), lang):
                continue
            rows.append(row)
        cur_page = int(res.get("page") or max(1, page))
        total_pages = res.get("total_pages")
        has_more = cur_page < (total_pages or 1)
        return {
            "results": rows,
            "page": cur_page,
            "total_pages": total_pages,
            "has_more": has_more,
        }

    async def download(
        self,
        book_id: str,
        on_progress=None,
        expected_size: int | None = None,
    ) -> tuple[bytes, dict]:
        try:
            bid = self.validate_id(book_id)
        except ValueError as e:
            raise SourceConfigError(str(e)) from e
        try:
            return await zlib.download(bid, on_progress=on_progress, expected_size=expected_size)
        except ZlibConfigError as e:
            raise SourceConfigError(str(e)) from e
        except ZlibUnavailable as e:
            raise SourceUnavailable(str(e)) from e


zlib_source = ZLibrarySource()
