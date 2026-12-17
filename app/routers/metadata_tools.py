"""Metadata candidates search, selective apply, and per-field locking routes."""
import asyncio
import json
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import db, metadata, services, webfetch
from ..auth import UserDep

router = APIRouter(prefix="/api")


class ApplyMetadataReq(BaseModel):
    fields: dict[str, Any] = Field(default_factory=dict)
    cover_url: str | None = None
    lock_applied: bool = False


class LocksReq(BaseModel):
    locked_fields: list[str] = Field(default_factory=list)


@router.get("/books/{book_id}/metadata/candidates")
async def get_metadata_candidates(
    book_id: int,
    q: str = "",
    isbn: str = "",
    user=UserDep,
):
    with db.conn() as con:
        if not services.book_visible(con, user["id"], book_id):
            raise HTTPException(404, "not found")
        row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not row:
            raise HTTPException(404, "not found")
        b = dict(row)

    query = q.strip()
    if not query:
        title = (b.get("title") or "").strip()
        authors = (b.get("authors") or "").strip()
        if title and title != "Unknown title":
            query = f"{title} {authors}".strip()
    search_isbn = isbn.strip() or ("" if q.strip() else (b.get("isbn") or "").strip())
    candidates = await metadata.search_candidates(query, isbn=search_isbn)
    return {"candidates": candidates}


@router.post("/books/{book_id}/metadata/apply")
async def apply_metadata(book_id: int, req: ApplyMetadataReq, user=UserDep):
    norm_fields = services.normalize_book_fields(req.fields)
    cover_url = (req.cover_url or "").strip()
    if not norm_fields and not cover_url:
        raise HTTPException(400, "nothing to apply")

    with db.conn() as con:
        b = dict(services.editable_book(con, book_id, user))

    written_ext: str | None = None
    cover_meta: dict[str, Any] = {}
    if cover_url:
        img = await webfetch._fetch_bytes(cover_url)
        ext = metadata._image_kind(img) if img else None
        if not img or not ext:
            raise HTTPException(400, "could not fetch a valid cover image")
        cover_meta = {"cover": img, "cover_ext": ext}
        written_ext = await asyncio.to_thread(
            services.write_cover,
            b["sha256"],
            cover_meta,
            b.get("cover_ext"),
            b.get("cover_mtime"),
        )

    updates: dict[str, Any] = dict(norm_fields)
    if written_ext:
        updates["cover_ext"] = written_ext
        updates["cover_color"] = cover_meta.get("cover_color")
        updates["cover_mtime"] = cover_meta.get("cover_mtime")

    if req.lock_applied:
        locked = services.parse_locked_fields(b.get("locked_fields"))
        for k in norm_fields:
            if k in services.LOCKABLE_FIELDS and k not in locked:
                locked.append(k)
        if written_ext and "cover" not in locked:
            locked.append("cover")
        updates["locked_fields"] = json.dumps(locked)

    with db.conn() as con:
        if updates:
            sets = ", ".join(f"{k}=?" for k in updates)
            con.execute(f"UPDATE books SET {sets} WHERE id=?", (*updates.values(), book_id))
        row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not row:
            raise HTTPException(404, "not found")
        return services.with_cover_v([dict(row)])[0]


@router.put("/books/{book_id}/locks")
def update_book_locks(book_id: int, req: LocksReq, user=UserDep):
    cleaned = [f for f in dict.fromkeys(req.locked_fields) if f in services.LOCKABLE_FIELDS]
    with db.conn() as con:
        services.editable_book(con, book_id, user)
        con.execute("UPDATE books SET locked_fields=? WHERE id=?", (json.dumps(cleaned), book_id))
    return {"locked_fields": cleaned}
