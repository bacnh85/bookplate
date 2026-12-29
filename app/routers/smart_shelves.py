"""Smart / Magic Shelves (rule-based dynamic shelves) & Author Discovery endpoints."""
from fastapi import APIRouter
from pydantic import BaseModel, Field

from .. import collections, library
from ..auth import UserDep

router = APIRouter(prefix="/api")


class SmartShelfCreateReq(BaseModel):
    name: str
    rules: dict = Field(default_factory=lambda: {"match": "all", "rules": []})
    sort_by: str = "recent"


class SmartShelfPatchReq(BaseModel):
    name: str | None = None
    rules: dict | None = None
    sort_by: str | None = None


class SmartShelfPreviewReq(BaseModel):
    match: str = "all"
    rules: list = Field(default_factory=list)
    sort_by: str = "recent"


@router.get("/smart-shelves")
def list_smart_shelves(include_counts: int = 0, user=UserDep):
    return collections.list_smart_shelves(user["id"], include_counts=bool(include_counts))


@router.post("/smart-shelves/preview")
def preview_smart_shelf(req: SmartShelfPreviewReq, user=UserDep):
    return collections.preview_smart_shelf(
        user["id"],
        match=req.match,
        rules=req.rules,
        sort_by=req.sort_by,
    )


@router.post("/smart-shelves")
def create_smart_shelf(req: SmartShelfCreateReq, user=UserDep):
    return collections.create_smart_shelf(
        user["id"],
        name=req.name,
        rules=req.rules,
        sort_by=req.sort_by,
    )


@router.patch("/smart-shelves/{shelf_id}")
def update_smart_shelf(shelf_id: int, req: SmartShelfPatchReq, user=UserDep):
    return collections.update_smart_shelf(
        user["id"],
        shelf_id,
        name=req.name,
        rules=req.rules,
        sort_by=req.sort_by,
    )


@router.delete("/smart-shelves/{shelf_id}")
def delete_smart_shelf(shelf_id: int, user=UserDep):
    return collections.delete_smart_shelf(user["id"], shelf_id)


@router.get("/smart-shelves/{shelf_id}/books")
def get_smart_shelf_books(shelf_id: int, user=UserDep):
    return collections.get_smart_shelf_books(user["id"], shelf_id)


@router.get("/authors")
def list_authors(user=UserDep):
    return library.list_authors(user["id"])


@router.get("/authors/{author_name:path}")
def get_author_hub(author_name: str, user=UserDep):
    return library.get_author_hub(user["id"], author_name)
