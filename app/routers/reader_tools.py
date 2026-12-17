"""Reader power-up endpoints: inline AI translation, neural TTS proxy,
custom reader fonts, and Readwise-compatible annotation JSON export."""
import re
from pathlib import Path

import httpx
from fastapi import APIRouter, File, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .. import ai, auth, db, services, settings, storage
from ..auth import AdminDep, UserDep

router = APIRouter(prefix="/api")

TTS_VOICES = ["alloy", "ash", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer"]
MAX_FONT_BYTES = 5 * 1024 * 1024
_ALLOWED_FONT_EXTS = {"woff2", "ttf", "otf"}
_FONT_MEDIA_TYPES = {
    "woff2": "font/woff2",
    "ttf": "font/ttf",
    "otf": "font/otf",
}
_SAFE_FONT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_VOICE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _fonts_dir() -> Path:
    return db.DATA_DIR / "fonts"


def _clean_family_name(filename: str) -> str:
    stem = Path(filename).stem
    cleaned = re.sub(r"[-_]+", " ", stem).strip()
    return cleaned or stem


def _validate_font_magic(ext: str, data: bytes) -> bool:
    if ext == "woff2":
        return data.startswith(b"wOF2")
    if ext == "ttf":
        return data.startswith((b"\x00\x01\x00\x00", b"true", b"typ1"))
    if ext == "otf":
        return data.startswith(b"OTTO")
    return False


def _sanitize_font_filename(raw_name: str, *, normalize_spaces: bool = True) -> tuple[str, str]:
    name = (raw_name or "").strip()
    if normalize_spaces:
        name = re.sub(r"\s+", "-", name)
    if not name or "/" in name or "\\" in name or ".." in name or name.startswith("."):
        raise HTTPException(400, "invalid font filename")
    if len(name) > 80 or not _SAFE_FONT_NAME_RE.fullmatch(name):
        raise HTTPException(400, "invalid font filename")
    if "." not in name:
        raise HTTPException(400, "font filename must include an extension (.woff2, .ttf, .otf)")
    stem, ext = name.rsplit(".", 1)
    ext = ext.lower()
    if not stem or ext not in _ALLOWED_FONT_EXTS:
        raise HTTPException(400, "unsupported font format (allowed: .woff2, .ttf, .otf)")
    return f"{stem}.{ext}", ext


def _resolve_font_path(raw_name: str) -> tuple[Path, str]:
    safe_name, ext = _sanitize_font_filename(raw_name, normalize_spaces=False)
    fdir = _fonts_dir().resolve()
    target = (fdir / safe_name).resolve()
    if target.parent != fdir:
        raise HTTPException(400, "invalid font path")
    return target, ext


# ---------- Inline AI Translation ----------

class TranslateReq(BaseModel):
    text: str = Field(min_length=1, max_length=3000)
    target_lang: str = Field(min_length=1, max_length=40)
    context: str = Field(default="", max_length=500)


@router.post("/translate")
async def translate_passage(req: TranslateReq, user=UserDep):
    text = req.text.strip()
    target_lang = req.target_lang.strip()
    if not text:
        raise HTTPException(422, "text must not be blank")
    if not target_lang:
        raise HTTPException(422, "target_lang must not be blank")

    rl_key = str(user["id"])
    auth.check_rate_limit("translate", rl_key, 30, 60)
    auth.record_attempt("translate", rl_key, 60)

    if not ai.ai_enabled():
        raise HTTPException(400, "AI translation is not configured (ask an admin to enable AI under Settings)")

    key, base, model = ai._cfg()
    system_prompt = (
        f"Translate the user's passage faithfully into {target_lang}. "
        "Return ONLY the translated text, preserving paragraph breaks and tone, with no preamble or quotes."
    )
    ctx = req.context.strip()
    user_msg = f"Context: {ctx}\n\n{text}" if ctx else text

    try:
        async with httpx.AsyncClient(timeout=25) as cx:
            r = await cx.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_msg},
                    ],
                    "temperature": 0.2,
                },
            )
    except httpx.TimeoutException as e:
        raise HTTPException(503, f"AI translation timed out: {e}") from e
    except httpx.HTTPError as e:
        raise HTTPException(503, f"AI translation endpoint unreachable: {e}") from e

    if r.status_code != 200:
        raise HTTPException(502, f"AI translation failed (HTTP {r.status_code})")

    try:
        translated = str(r.json()["choices"][0]["message"]["content"]).strip()
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise HTTPException(502, "AI translation endpoint returned an invalid response") from e

    return {"translation": translated, "target_lang": target_lang}


# ---------- Neural TTS ----------

def _tts_cfg() -> tuple[bool, str, str, str, str]:
    enabled_flag = settings.get("tts.enabled", "0") == "1"
    tts_key = settings.get("tts.api_key").strip()
    tts_base = settings.get("tts.base_url").strip()
    ai_key = settings.get("ai.api_key").strip()
    ai_base = settings.get("ai.base_url").strip()
    configured = enabled_flag and bool(tts_key or tts_base or ai_key)
    base = (tts_base or ai_base or "https://api.openai.com/v1").rstrip("/")
    key = tts_key if tts_base else (tts_key or ai_key)
    model = settings.get("tts.model", "tts-1").strip() or "tts-1"
    voice = settings.get("tts.voice", "alloy").strip() or "alloy"
    return configured, base, key, model, voice


@router.get("/tts/config")
def get_tts_config(user=UserDep):
    configured, _base, _key, model, voice = _tts_cfg()
    return {
        "enabled": configured,
        "voice": voice,
        "model": model,
        "voices": TTS_VOICES,
    }


class TtsReq(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    voice: str = Field(default="", max_length=64)
    speed: float = Field(default=1.0, ge=0.5, le=2.0)


@router.post("/tts")
async def synthesize_tts(req: TtsReq, user=UserDep):
    text = req.text.strip()
    if not text:
        raise HTTPException(422, "text must not be blank")

    rl_key = str(user["id"])
    auth.check_rate_limit("tts", rl_key, 60, 60)
    auth.record_attempt("tts", rl_key, 60)

    configured, base, key, model, default_voice = _tts_cfg()
    if not configured:
        raise HTTPException(400, "Neural TTS is not configured")

    chosen_voice = (req.voice or default_voice).strip() or "alloy"
    if not _VOICE_RE.fullmatch(chosen_voice):
        raise HTTPException(422, "invalid voice name")

    headers = {"Authorization": f"Bearer {key}"} if key else {}
    payload = {
        "model": model,
        "input": text,
        "voice": chosen_voice,
        "speed": req.speed,
        "response_format": "mp3",
    }

    try:
        async with httpx.AsyncClient(timeout=30) as cx:
            r = await cx.post(f"{base}/audio/speech", headers=headers, json=payload)
    except httpx.TimeoutException as e:
        raise HTTPException(503, f"Neural TTS timed out: {e}") from e
    except httpx.HTTPError as e:
        raise HTTPException(503, f"Neural TTS endpoint unreachable: {e}") from e

    if r.status_code != 200:
        raise HTTPException(502, f"Neural TTS failed (HTTP {r.status_code})")

    return Response(r.content, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


# ---------- Custom Reader Fonts ----------

def _font_meta(p: Path, ext: str) -> dict:
    return {
        "filename": p.name,
        "family": _clean_family_name(p.name),
        "ext": ext,
        "size": p.stat().st_size,
        "url": f"/api/fonts/{p.name}",
    }


@router.get("/fonts")
def list_fonts(user=UserDep):
    fdir = _fonts_dir()
    if not fdir.is_dir():
        return []
    out = []
    for p in sorted(fdir.iterdir(), key=lambda x: x.name.lower()):
        if not p.is_file() or p.name.startswith(".") or "." not in p.name:
            continue
        ext = p.suffix.lstrip(".").lower()
        if ext in _ALLOWED_FONT_EXTS and _SAFE_FONT_NAME_RE.fullmatch(p.name):
            out.append(_font_meta(p, ext))
    return out


@router.post("/admin/fonts")
async def upload_font(file: UploadFile = File(...), admin=AdminDep):
    safe_name, ext = _sanitize_font_filename(file.filename or "")
    data = await file.read(MAX_FONT_BYTES + 1)
    if len(data) > MAX_FONT_BYTES:
        raise HTTPException(413, "font file exceeds 5 MB limit")
    if not _validate_font_magic(ext, data):
        raise HTTPException(400, f"invalid {ext} font file")

    fdir = _fonts_dir()
    fdir.mkdir(parents=True, exist_ok=True)
    dest = fdir / safe_name
    storage.write_bytes_atomic(dest, data)
    services.log_audit(admin, "admin.font.upload", target=safe_name, detail=f"{len(data)} bytes")
    return _font_meta(dest, ext)


@router.delete("/admin/fonts/{filename:path}")
def delete_font(filename: str, admin=AdminDep):
    target, _ext = _resolve_font_path(filename)
    if not target.is_file():
        raise HTTPException(404, "font not found")
    target.unlink()
    services.log_audit(admin, "admin.font.delete", target=target.name)
    return {"ok": True}


@router.get("/fonts/{filename:path}")
def get_font(filename: str, user=UserDep):
    target, ext = _resolve_font_path(filename)
    if not target.is_file():
        raise HTTPException(404, "font not found")
    return FileResponse(
        target,
        media_type=_FONT_MEDIA_TYPES[ext],
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600",
        },
    )


# ---------- Readwise-compatible JSON Annotation Export ----------

@router.get("/annotations/export.json")
def export_annotations_json(book_id: int | None = None, user=UserDep):
    """Annotations as a Readwise-compatible JSON array."""
    with db.conn() as con:
        if book_id is not None and not services.book_visible(con, user["id"], book_id):
            raise HTTPException(404, "not found")
        params: list = [user["id"], user["id"], user["id"], user["id"]]
        sql = f"""SELECT a.*, b.title, b.authors FROM annotations a
                 JOIN books b ON b.id=a.book_id
                 WHERE a.user_id=? AND a.book_id IN ({services.visible_book_ids_sql('?')})"""
        if book_id is not None:
            sql += " AND a.book_id=?"
            params.append(book_id)
        sql += " ORDER BY b.title, a.id"
        rows = [dict(r) for r in con.execute(sql, params)]
    return [
        {
            "text": r["text"],
            "title": r["title"],
            "author": r["authors"],
            "note": r["note"],
            "location": r["cfi"],
            "color": r["color"],
            "kind": r["kind"],
            "highlighted_at": r["created_at"],
        }
        for r in rows
    ]
