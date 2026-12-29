"""Thin HTTP adapter for cross-book Notebook, Vocabulary, Daily Review, and Kindle/Kobo importers.

All business logic, SQL, SM-2 scheduling, parsing, and exporters live in `app.notebook`.
"""
import asyncio

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field, field_validator

from .. import notebook
from ..auth import UserDep

router = APIRouter(prefix="/api")


def _export_response(res: notebook.ExportFile) -> Response:
    return Response(
        content=res.body,
        media_type=res.media_type,
        headers={"Content-Disposition": f'attachment; filename="{res.filename}"'},
    )


# ---------- A. Cross-Book Notebook & Tags ----------

@router.get("/notebook/highlights")
def list_notebook_highlights(
    q: str = "",
    book_id: int | None = None,
    tag: str = "",
    color: str = "",
    kind: str = "",
    source: str = "all",
    member: str = "",
    favorited: int = 0,
    review_state: str = "",
    limit: int = 100,
    offset: int = 0,
    user=UserDep,
):
    return notebook.list_notebook_highlights(
        user["id"],
        q=q,
        book_id=book_id,
        tag=tag,
        color=color,
        kind=kind,
        source=source,
        member=member,
        favorited=favorited,
        review_state=review_state,
        limit=limit,
        offset=offset,
    )


@router.get("/notebook/tags")
def list_notebook_tags(source: str = "all", user=UserDep):
    return notebook.list_notebook_tags(user["id"], source=source)


class LinkExternalReq(BaseModel):
    book_id: int
    source_title: str = ""
    source_authors: str = ""
    annotation_ids: list[int] | None = None


@router.post("/notebook/link")
def link_external_highlights(req: LinkExternalReq, user=UserDep):
    return notebook.link_external_highlights(
        user["id"],
        req.book_id,
        source_title=req.source_title,
        source_authors=req.source_authors,
        annotation_ids=req.annotation_ids,
    )


@router.get("/notebook/export")
def export_notebook(
    format: str = "markdown",
    q: str = "",
    tag: str = "",
    book_id: int | None = None,
    source: str = "all",
    member: str = "",
    color: str = "",
    kind: str = "",
    favorited: int = 0,
    user=UserDep,
):
    res = notebook.export_notebook(
        user["id"],
        format=format,
        q=q,
        tag=tag,
        book_id=book_id,
        source=source,
        member=member,
        color=color,
        kind=kind,
        favorited=favorited,
    )
    return _export_response(res)


# ---------- B. Vocabulary Builder ----------

class VocabCreateReq(BaseModel):
    word: str = Field(min_length=1, max_length=200)
    definition: str = Field(default="", max_length=4000)
    translation: str = Field(default="", max_length=2000)
    target_lang: str = Field(default="", max_length=40)
    context_sentence: str = Field(default="", max_length=2000)
    notes: str = Field(default="", max_length=2000)
    tags: str = Field(default="", max_length=500)
    book_id: int | None = None
    cfi: str = Field(default="", max_length=512)
    source_title: str = Field(default="", max_length=300)
    source_authors: str = Field(default="", max_length=300)
    source_kind: str = Field(default="bookplate", max_length=32)

    @field_validator("word")
    @classmethod
    def _validate_word(cls, v: str) -> str:
        if not notebook.norm_word(v):
            raise ValueError("word must not be empty")
        return v


class VocabPatchReq(BaseModel):
    word: str | None = Field(default=None, min_length=1, max_length=200)
    definition: str | None = Field(default=None, max_length=4000)
    translation: str | None = Field(default=None, max_length=2000)
    target_lang: str | None = Field(default=None, max_length=40)
    context_sentence: str | None = Field(default=None, max_length=2000)
    notes: str | None = Field(default=None, max_length=2000)
    tags: str | None = Field(default=None, max_length=500)
    state: str | None = Field(default=None, pattern="^(new|learning|review|suspended)$")

    @field_validator("word")
    @classmethod
    def _validate_word(cls, v: str | None) -> str | None:
        if v is not None and not notebook.norm_word(v):
            raise ValueError("word must not be empty")
        return v


@router.get("/vocab")
def list_vocab(
    q: str = "",
    book_id: int | None = None,
    tag: str = "",
    state: str = "",
    limit: int = 100,
    offset: int = 0,
    user=UserDep,
):
    return notebook.list_vocab(
        user["id"], q=q, book_id=book_id, tag=tag, state=state, limit=limit, offset=offset
    )


@router.post("/vocab")
def save_vocab(req: VocabCreateReq, user=UserDep):
    return notebook.save_vocab(user["id"], **req.model_dump())


@router.patch("/vocab/{vocab_id}")
def update_vocab(vocab_id: int, req: VocabPatchReq, user=UserDep):
    return notebook.update_vocab(user["id"], vocab_id, **req.model_dump())


@router.delete("/vocab/{vocab_id}")
def delete_vocab(vocab_id: int, user=UserDep):
    return notebook.delete_vocab(user["id"], vocab_id)


@router.get("/vocab/export")
def export_vocab(
    format: str = "anki",
    q: str = "",
    tag: str = "",
    state: str = "",
    book_id: int | None = None,
    user=UserDep,
):
    res = notebook.export_vocab(user["id"], format=format, q=q, tag=tag, state=state, book_id=book_id)
    return _export_response(res)


# ---------- C. Hybrid Daily Review ----------

class ReviewSettingsReq(BaseModel):
    daily_highlights: int = Field(ge=0, le=50, default=5)
    daily_vocab: int = Field(ge=0, le=100, default=10)
    include_external: bool = True


@router.get("/review/settings")
def get_review_settings(user=UserDep):
    return notebook.get_review_settings(user["id"])


@router.put("/review/settings")
def update_review_settings(req: ReviewSettingsReq, user=UserDep):
    return notebook.update_review_settings(
        user["id"],
        daily_highlights=req.daily_highlights,
        daily_vocab=req.daily_vocab,
        include_external=req.include_external,
    )


@router.get("/review/today")
def get_daily_review(user=UserDep):
    return notebook.get_daily_review(user["id"])


class ReviewSubmitReq(BaseModel):
    item_type: str = Field(pattern="^(highlight|vocab)$")
    item_id: int
    action: str


@router.post("/review/submit")
def submit_review(req: ReviewSubmitReq, user=UserDep):
    return notebook.submit_review(
        user["id"], item_type=req.item_type, item_id=req.item_id, action=req.action
    )


class ReviewUndoReq(BaseModel):
    log_id: int | None = None


@router.post("/review/undo")
def undo_review(req: ReviewUndoReq | None = None, user=UserDep):
    return notebook.undo_review(user["id"], log_id=req.log_id if req else None)


# ---------- D. Kindle & Kobo Importers ----------

@router.post("/notebook/import/kindle")
async def import_kindle_clippings(
    file: UploadFile = File(...),
    dry_run: bool = Form(False),
    add_unmatched_to_wishlist: bool = Form(False),
    user=UserDep,
):
    raw = await file.read(notebook.MAX_CLIPPINGS_BYTES + 1)
    if len(raw) > notebook.MAX_CLIPPINGS_BYTES:
        raise HTTPException(413, "Clippings file exceeds 20 MB limit")
    return await asyncio.to_thread(
        notebook.import_kindle_clippings,
        user["id"],
        raw,
        dry_run=dry_run,
        add_unmatched_to_wishlist=add_unmatched_to_wishlist,
    )


@router.post("/notebook/import/kobo")
async def import_kobo_sqlite(
    file: UploadFile = File(...),
    dry_run: bool = Form(False),
    add_unmatched_to_wishlist: bool = Form(False),
    user=UserDep,
):
    raw = await file.read(notebook.MAX_KOBO_DB_BYTES + 1)
    if len(raw) > notebook.MAX_KOBO_DB_BYTES:
        raise HTTPException(413, "Kobo database exceeds 100 MB limit")
    return await asyncio.to_thread(
        notebook.import_kobo_sqlite,
        user["id"],
        raw,
        dry_run=dry_run,
        add_unmatched_to_wishlist=add_unmatched_to_wishlist,
    )
