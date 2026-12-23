"""Metadata candidates search, selective apply, and per-field locking routes."""
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from .. import ingestion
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
    return await ingestion.search_metadata_candidates(user, book_id, query=q, isbn=isbn)


@router.post("/books/{book_id}/metadata/apply")
async def apply_metadata(book_id: int, req: ApplyMetadataReq, user=UserDep):
    return await ingestion.apply_metadata_changes(
        user,
        book_id,
        fields=req.fields,
        cover_url=req.cover_url,
        lock_applied=req.lock_applied,
    )


@router.put("/books/{book_id}/locks")
def update_book_locks(book_id: int, req: LocksReq, user=UserDep):
    return ingestion.update_book_locks(user, book_id, req.locked_fields)
