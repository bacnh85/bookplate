"""OPDS 1.2 (pagination, OpenSearch, Navigation, Collections/Series/Authors) + OPDS 2.0 JSON."""
import json
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .. import db, opds, services
from ..auth import UserDep
from .smart_shelves import evaluate_smart_shelf

router = APIRouter()
ATOM_CT = "application/atom+xml;profile=opds-catalog"


def _visible_books(con, uid: int, *, q: str = "", page: int = 1, size: int = 50):
    page = max(1, page)
    size = max(1, min(200, size))
    where = f"b.id IN ({services.visible_book_ids_sql(':uid')})"
    params: dict = {"uid": uid, "lim": size, "off": (page - 1) * size}
    if q.strip():
        terms = services.fts_query(q)
        if terms:
            where += " AND b.id IN (SELECT rowid FROM books_fts WHERE books_fts MATCH :q)"
            params["q"] = terms
    total = con.execute(f"SELECT COUNT(*) c FROM books b WHERE {where}", params).fetchone()["c"]
    rows = [dict(r) for r in con.execute(
        f"SELECT b.* FROM books b WHERE {where} ORDER BY b.created_at DESC, b.id DESC LIMIT :lim OFFSET :off",
        params,
    )]
    return rows, total, page, size


def _page_links(base: str, page: int, size: int, total: int, q: str = "") -> tuple[str, str]:
    qs = f"&q={quote(q)}" if q else ""
    prev_url = f"{base}?page={page - 1}&size={size}{qs}" if page > 1 else ""
    next_url = f"{base}?page={page + 1}&size={size}{qs}" if page * size < total else ""
    return prev_url, next_url


def _safe_self_url(request: Request) -> str:
    return quote(str(request.url.path), safe="/")


@router.get("/opds")
def opds_catalog(request: Request, q: str = "", page: int = 1, size: int = 50, user=UserDep):
    with db.conn() as con:
        rows, total, p, sz = _visible_books(con, user["id"], q=q, page=page, size=size)
    prev_url, next_url = _page_links("/opds", p, sz, total, q)
    return Response(
        opds.catalog(rows, _safe_self_url(request), next_url=next_url, prev_url=prev_url),
        media_type=ATOM_CT,
    )


@router.get("/opds/opensearch.xml")
def opds_opensearch():
    return Response(opds.opensearch_xml(), media_type="application/opensearchdescription+xml")


@router.get("/opds/nav")
def opds_nav(request: Request, user=UserDep):
    items = [
        {"id": "urn:bookplate:nav:all", "title": "All Books", "href": "/opds", "summary": "Complete library shelf"},
        {"id": "urn:bookplate:nav:collections", "title": "Collections", "href": "/opds/collections", "summary": "Browse by collection"},
        {"id": "urn:bookplate:nav:smart_shelves", "title": "Smart Shelves", "href": "/opds/smart-shelves", "summary": "Rule-based dynamic shelves"},
        {"id": "urn:bookplate:nav:series", "title": "Series", "href": "/opds/series", "summary": "Browse by series"},
        {"id": "urn:bookplate:nav:authors", "title": "Authors", "href": "/opds/authors", "summary": "Browse by author"},
    ]
    return Response(opds.navigation_feed(items, _safe_self_url(request), title="Bookplate Catalog"), media_type=ATOM_CT)


@router.get("/opds/collections")
def opds_collections(request: Request, user=UserDep):
    with db.conn() as con:
        cols = con.execute(
            f"""SELECT c.id, c.name, COUNT(cb.book_id) c
               FROM collections c
               LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=:uid
               LEFT JOIN collection_books cb ON cb.collection_id=c.id
                    AND cb.book_id IN ({services.visible_book_ids_sql(':uid')})
               WHERE (c.user_id=:uid OR cs.to_user IS NOT NULL)
               GROUP BY c.id ORDER BY c.name COLLATE NOCASE""",
            {"uid": user["id"]},
        ).fetchall()
    items = [
        {"id": f"urn:bookplate:col:{r['id']}", "title": r["name"],
         "href": f"/opds/collections/{r['id']}", "summary": f"{r['c']} book(s)"}
        for r in cols
    ]
    return Response(opds.navigation_feed(items, _safe_self_url(request), title="Collections"), media_type=ATOM_CT)


@router.get("/opds/collections/{collection_id}")
def opds_collection_books(collection_id: int, request: Request, user=UserDep):
    with db.conn() as con:
        col = con.execute(
            """SELECT c.id, c.name
               FROM collections c
               LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=:uid
               WHERE c.id=:cid AND (c.user_id=:uid OR cs.to_user IS NOT NULL)""",
            {"cid": collection_id, "uid": user["id"]},
        ).fetchone()
        if not col:
            raise HTTPException(404, "not found")
        rows = [dict(r) for r in con.execute(
            f"""SELECT b.* FROM books b JOIN collection_books cb ON cb.book_id=b.id
               WHERE cb.collection_id=:cid AND b.id IN ({services.visible_book_ids_sql(':uid')})
               ORDER BY cb.added_at DESC, b.id DESC""",
            {"cid": collection_id, "uid": user["id"]},
        )]
    return Response(opds.catalog(rows, _safe_self_url(request), title=col["name"]), media_type=ATOM_CT)


@router.get("/opds/smart-shelves")
def opds_smart_shelves(request: Request, user=UserDep):
    with db.conn() as con:
        shelves = con.execute(
            "SELECT id, name, rules_json, sort_by FROM smart_shelves WHERE user_id=? ORDER BY name COLLATE NOCASE",
            (user["id"],),
        ).fetchall()
        items = []
        for r in shelves:
            rules = json.loads(r["rules_json"] or "{}")
            cnt = len(evaluate_smart_shelf(con, user["id"], rules, r["sort_by"]))
            items.append({
                "id": f"urn:bookplate:smart-shelf:{r['id']}",
                "title": r["name"],
                "href": f"/opds/smart-shelves/{r['id']}",
                "summary": f"{cnt} book(s)",
            })
    return Response(opds.navigation_feed(items, _safe_self_url(request), title="Smart Shelves"), media_type=ATOM_CT)


@router.get("/opds/smart-shelves/{shelf_id}")
def opds_smart_shelf_books(shelf_id: int, request: Request, user=UserDep):
    with db.conn() as con:
        row = con.execute(
            "SELECT id, name, rules_json, sort_by FROM smart_shelves WHERE id=? AND user_id=?",
            (shelf_id, user["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(404, "not found")
        rules = json.loads(row["rules_json"] or "{}")
        rows = evaluate_smart_shelf(con, user["id"], rules, row["sort_by"])
    return Response(opds.catalog(rows, _safe_self_url(request), title=row["name"]), media_type=ATOM_CT)


@router.get("/opds/series")
def opds_series(request: Request, user=UserDep):
    with db.conn() as con:
        rows = con.execute(
            f"""SELECT b.series, COUNT(*) c FROM books b
               WHERE b.series IS NOT NULL AND b.series != '' AND b.id IN ({services.visible_book_ids_sql(':uid')})
               GROUP BY LOWER(b.series) ORDER BY b.series COLLATE NOCASE""",
            {"uid": user["id"]},
        ).fetchall()
    items = [
        {"id": f"urn:bookplate:series:{r['series']}", "title": r["series"],
         "href": f"/opds/series/{opds.url_quote(r['series'])}", "summary": f"{r['c']} book(s)"}
        for r in rows
    ]
    return Response(opds.navigation_feed(items, _safe_self_url(request), title="Series"), media_type=ATOM_CT)


@router.get("/opds/series/{series_name:path}")
def opds_series_books(series_name: str, request: Request, user=UserDep):
    with db.conn() as con:
        rows = [dict(r) for r in con.execute(
            f"""SELECT b.* FROM books b
               WHERE LOWER(b.series)=LOWER(:sname) AND b.id IN ({services.visible_book_ids_sql(':uid')})
               ORDER BY b.series_index IS NULL, b.series_index, b.title""",
            {"sname": series_name, "uid": user["id"]},
        )]
    return Response(opds.catalog(rows, _safe_self_url(request), title=series_name), media_type=ATOM_CT)


@router.get("/opds/authors")
def opds_authors(request: Request, user=UserDep):
    with db.conn() as con:
        rows = con.execute(
            f"""SELECT b.authors, COUNT(*) c FROM books b
               WHERE b.authors IS NOT NULL AND b.authors != '' AND b.id IN ({services.visible_book_ids_sql(':uid')})
               GROUP BY LOWER(b.authors) ORDER BY b.authors COLLATE NOCASE""",
            {"uid": user["id"]},
        ).fetchall()
    items = [
        {"id": f"urn:bookplate:author:{r['authors']}", "title": r["authors"],
         "href": f"/opds/authors/{opds.url_quote(r['authors'])}", "summary": f"{r['c']} book(s)"}
        for r in rows
    ]
    return Response(opds.navigation_feed(items, _safe_self_url(request), title="Authors"), media_type=ATOM_CT)


@router.get("/opds/authors/{author_name:path}")
def opds_author_books(author_name: str, request: Request, user=UserDep):
    with db.conn() as con:
        rows = [dict(r) for r in con.execute(
            f"""SELECT b.* FROM books b
               WHERE LOWER(b.authors)=LOWER(:aname) AND b.id IN ({services.visible_book_ids_sql(':uid')})
               ORDER BY b.title""",
            {"aname": author_name, "uid": user["id"]},
        )]
    return Response(opds.catalog(rows, _safe_self_url(request), title=author_name), media_type=ATOM_CT)


@router.get("/opds/v2")
def opds2_feed(request: Request, q: str = "", page: int = 1, size: int = 50, user=UserDep):
    with db.conn() as con:
        rows, total, p, sz = _visible_books(con, user["id"], q=q, page=page, size=size)
    prev_url, next_url = _page_links("/opds/v2", p, sz, total, q)
    doc = opds.opds2_catalog(rows, _safe_self_url(request), total=total, page=p, size=sz,
                             next_url=next_url, prev_url=prev_url)
    return JSONResponse(doc, media_type="application/opds+json")
