"""OPDS 1.2 (pagination, OpenSearch, Navigation, Collections/Series/Authors) + OPDS 2.0 JSON."""
from collections import Counter
import json
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .. import db, library, opds, services
from ..auth import UserDep
from ..collections import evaluate_smart_shelf

router = APIRouter()
ATOM_CT = "application/atom+xml;profile=opds-catalog"
OPDS2_CT = opds.OPDS2_CT


def _norm_page(page: int, size: int) -> tuple[int, int]:
    return max(1, page), max(1, min(200, size))


def _paginate_list(items: list[dict], page: int, size: int) -> tuple[list[dict], int, int, int]:
    p, sz = _norm_page(page, size)
    total = len(items)
    start = (p - 1) * sz
    return items[start : start + sz], total, p, sz


def _visible_books(con, uid: int, *, q: str = "", page: int = 1, size: int = 50):
    page, size = _norm_page(page, size)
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


def _collection_rows(con, uid: int):
    return con.execute(
        f"""SELECT c.id, c.name, COUNT(cb.book_id) c
           FROM collections c
           LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=:uid
           LEFT JOIN collection_books cb ON cb.collection_id=c.id
                AND cb.book_id IN ({services.visible_book_ids_sql(':uid')})
           WHERE (c.user_id=:uid OR cs.to_user IS NOT NULL)
           GROUP BY c.id ORDER BY c.name COLLATE NOCASE""",
        {"uid": uid},
    ).fetchall()


def _collection_books(con, uid: int, collection_id: int, page: int, size: int):
    col = con.execute(
        """SELECT c.id, c.name
           FROM collections c
           LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=:uid
           WHERE c.id=:cid AND (c.user_id=:uid OR cs.to_user IS NOT NULL)""",
        {"cid": collection_id, "uid": uid},
    ).fetchone()
    if not col:
        raise HTTPException(404, "not found")
    p, sz = _norm_page(page, size)
    total = con.execute(
        f"""SELECT COUNT(*) c FROM collection_books cb
            WHERE cb.collection_id=:cid AND cb.book_id IN ({services.visible_book_ids_sql(':uid')})""",
        {"cid": collection_id, "uid": uid},
    ).fetchone()["c"]
    rows = [dict(r) for r in con.execute(
        f"""SELECT b.* FROM books b JOIN collection_books cb ON cb.book_id=b.id
           WHERE cb.collection_id=:cid AND b.id IN ({services.visible_book_ids_sql(':uid')})
           ORDER BY cb.added_at DESC, b.id DESC LIMIT :lim OFFSET :off""",
        {"cid": collection_id, "uid": uid, "lim": sz, "off": (p - 1) * sz},
    )]
    return col, rows, total, p, sz


def _smart_shelf_items(con, uid: int) -> list[dict]:
    shelves = con.execute(
        "SELECT id, name, rules_json, sort_by FROM smart_shelves WHERE user_id=? ORDER BY name COLLATE NOCASE",
        (uid,),
    ).fetchall()
    out = []
    for r in shelves:
        rules = json.loads(r["rules_json"] or "{}")
        cnt = len(evaluate_smart_shelf(con, uid, rules, r["sort_by"]))
        out.append({"id": r["id"], "name": r["name"], "count": cnt})
    return out


def _smart_shelf_books(con, uid: int, shelf_id: int, page: int, size: int):
    row = con.execute(
        "SELECT id, name, rules_json, sort_by FROM smart_shelves WHERE id=? AND user_id=?",
        (shelf_id, uid),
    ).fetchone()
    if not row:
        raise HTTPException(404, "not found")
    rules = json.loads(row["rules_json"] or "{}")
    all_rows = evaluate_smart_shelf(con, uid, rules, row["sort_by"])
    rows, total, p, sz = _paginate_list(all_rows, page, size)
    return row, rows, total, p, sz


def _series_rows(con, uid: int):
    return con.execute(
        f"""SELECT b.series, COUNT(*) c FROM books b
           WHERE b.series IS NOT NULL AND b.series != '' AND b.id IN ({services.visible_book_ids_sql(':uid')})
           GROUP BY LOWER(b.series) ORDER BY b.series COLLATE NOCASE""",
        {"uid": uid},
    ).fetchall()


def _series_books(con, uid: int, series_name: str, page: int, size: int):
    p, sz = _norm_page(page, size)
    total = con.execute(
        f"""SELECT COUNT(*) c FROM books b
            WHERE LOWER(b.series)=LOWER(:sname) AND b.id IN ({services.visible_book_ids_sql(':uid')})""",
        {"sname": series_name, "uid": uid},
    ).fetchone()["c"]
    rows = [dict(r) for r in con.execute(
        f"""SELECT b.* FROM books b
           WHERE LOWER(b.series)=LOWER(:sname) AND b.id IN ({services.visible_book_ids_sql(':uid')})
           ORDER BY b.series_index IS NULL, b.series_index, b.title LIMIT :lim OFFSET :off""",
        {"sname": series_name, "uid": uid, "lim": sz, "off": (p - 1) * sz},
    )]
    return rows, total, p, sz


def _author_entries(con, uid: int) -> list[dict]:
    rows = con.execute(
        f"""SELECT b.id, b.authors FROM books b
            WHERE b.authors IS NOT NULL AND b.authors != ''
              AND b.id IN ({services.visible_book_ids_sql(':uid')})""",
        {"uid": uid},
    ).fetchall()
    agg: dict[str, dict] = {}
    for r in rows:
        seen_in_book: set[str] = set()
        for tok in library.split_authors(r["authors"]):
            key = tok.casefold()
            if key in seen_in_book:
                continue
            seen_in_book.add(key)
            entry = agg.get(key)
            if entry is None:
                entry = {"names": Counter(), "count": 0}
                agg[key] = entry
            entry["names"][tok] += 1
            entry["count"] += 1
    out = [
        {"name": entry["names"].most_common(1)[0][0], "count": entry["count"]}
        for entry in agg.values()
    ]
    out.sort(key=lambda x: x["name"].casefold())
    return out


def _author_books(con, uid: int, author_name: str, page: int, size: int):
    target = (author_name or "").strip().casefold()
    all_rows = [
        dict(r)
        for r in con.execute(
            f"""SELECT b.* FROM books b
                WHERE b.authors IS NOT NULL AND b.authors != ''
                  AND b.id IN ({services.visible_book_ids_sql(':uid')})
                ORDER BY b.title""",
            {"uid": uid},
        )
    ]
    matched = [
        b for b in all_rows
        if any(a.casefold() == target for a in library.split_authors(b.get("authors")))
    ]
    return _paginate_list(matched, page, size)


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
        cols = _collection_rows(con, user["id"])
    items = [
        {"id": f"urn:bookplate:col:{r['id']}", "title": r["name"],
         "href": f"/opds/collections/{r['id']}", "summary": f"{r['c']} book(s)"}
        for r in cols
    ]
    return Response(opds.navigation_feed(items, _safe_self_url(request), title="Collections"), media_type=ATOM_CT)


@router.get("/opds/collections/{collection_id}")
def opds_collection_books(collection_id: int, request: Request, page: int = 1, size: int = 50, user=UserDep):
    with db.conn() as con:
        col, rows, total, p, sz = _collection_books(con, user["id"], collection_id, page, size)
    prev_url, next_url = _page_links(f"/opds/collections/{collection_id}", p, sz, total)
    return Response(
        opds.catalog(rows, _safe_self_url(request), title=col["name"], next_url=next_url, prev_url=prev_url),
        media_type=ATOM_CT,
    )


@router.get("/opds/smart-shelves")
def opds_smart_shelves(request: Request, user=UserDep):
    with db.conn() as con:
        shelves = _smart_shelf_items(con, user["id"])
    items = [
        {
            "id": f"urn:bookplate:smart-shelf:{r['id']}",
            "title": r["name"],
            "href": f"/opds/smart-shelves/{r['id']}",
            "summary": f"{r['count']} book(s)",
        }
        for r in shelves
    ]
    return Response(opds.navigation_feed(items, _safe_self_url(request), title="Smart Shelves"), media_type=ATOM_CT)


@router.get("/opds/smart-shelves/{shelf_id}")
def opds_smart_shelf_books(shelf_id: int, request: Request, page: int = 1, size: int = 50, user=UserDep):
    with db.conn() as con:
        row, rows, total, p, sz = _smart_shelf_books(con, user["id"], shelf_id, page, size)
    prev_url, next_url = _page_links(f"/opds/smart-shelves/{shelf_id}", p, sz, total)
    return Response(
        opds.catalog(rows, _safe_self_url(request), title=row["name"], next_url=next_url, prev_url=prev_url),
        media_type=ATOM_CT,
    )


@router.get("/opds/series")
def opds_series(request: Request, user=UserDep):
    with db.conn() as con:
        rows = _series_rows(con, user["id"])
    items = [
        {"id": f"urn:bookplate:series:{r['series']}", "title": r["series"],
         "href": f"/opds/series/{opds.url_quote(r['series'])}", "summary": f"{r['c']} book(s)"}
        for r in rows
    ]
    return Response(opds.navigation_feed(items, _safe_self_url(request), title="Series"), media_type=ATOM_CT)


@router.get("/opds/series/{series_name:path}")
def opds_series_books(series_name: str, request: Request, page: int = 1, size: int = 50, user=UserDep):
    with db.conn() as con:
        rows, total, p, sz = _series_books(con, user["id"], series_name, page, size)
    prev_url, next_url = _page_links(f"/opds/series/{opds.url_quote(series_name)}", p, sz, total)
    return Response(
        opds.catalog(rows, _safe_self_url(request), title=series_name, next_url=next_url, prev_url=prev_url),
        media_type=ATOM_CT,
    )


@router.get("/opds/authors")
def opds_authors(request: Request, user=UserDep):
    with db.conn() as con:
        authors = _author_entries(con, user["id"])
    items = [
        {"id": f"urn:bookplate:author:{r['name']}", "title": r["name"],
         "href": f"/opds/authors/{opds.url_quote(r['name'])}", "summary": f"{r['count']} book(s)"}
        for r in authors
    ]
    return Response(opds.navigation_feed(items, _safe_self_url(request), title="Authors"), media_type=ATOM_CT)


@router.get("/opds/authors/{author_name:path}")
def opds_author_books(author_name: str, request: Request, page: int = 1, size: int = 50, user=UserDep):
    with db.conn() as con:
        rows, total, p, sz = _author_books(con, user["id"], author_name, page, size)
    prev_url, next_url = _page_links(f"/opds/authors/{opds.url_quote(author_name)}", p, sz, total)
    return Response(
        opds.catalog(rows, _safe_self_url(request), title=author_name, next_url=next_url, prev_url=prev_url),
        media_type=ATOM_CT,
    )


@router.get("/opds/v2")
def opds2_feed(request: Request, q: str = "", page: int = 1, size: int = 50, user=UserDep):
    with db.conn() as con:
        rows, total, p, sz = _visible_books(con, user["id"], q=q, page=page, size=size)
    prev_url, next_url = _page_links("/opds/v2", p, sz, total, q)
    doc = opds.opds2_catalog(rows, _safe_self_url(request), total=total, page=p, size=sz,
                             next_url=next_url, prev_url=prev_url)
    return JSONResponse(doc, media_type=OPDS2_CT)


@router.get("/opds/v2/collections")
def opds2_collections(request: Request, user=UserDep):
    with db.conn() as con:
        cols = _collection_rows(con, user["id"])
    items = [
        {"title": r["name"], "href": f"/opds/v2/collections/{r['id']}", "type": OPDS2_CT, "numberOfItems": r["c"]}
        for r in cols
    ]
    return JSONResponse(opds.opds2_navigation_feed(items, _safe_self_url(request), title="Collections"), media_type=OPDS2_CT)


@router.get("/opds/v2/collections/{collection_id}")
def opds2_collection_books(collection_id: int, request: Request, page: int = 1, size: int = 50, user=UserDep):
    with db.conn() as con:
        col, rows, total, p, sz = _collection_books(con, user["id"], collection_id, page, size)
    prev_url, next_url = _page_links(f"/opds/v2/collections/{collection_id}", p, sz, total)
    doc = opds.opds2_catalog(rows, _safe_self_url(request), title=col["name"], total=total,
                             page=p, size=sz, next_url=next_url, prev_url=prev_url)
    return JSONResponse(doc, media_type=OPDS2_CT)


@router.get("/opds/v2/smart-shelves")
def opds2_smart_shelves(request: Request, user=UserDep):
    with db.conn() as con:
        shelves = _smart_shelf_items(con, user["id"])
    items = [
        {"title": r["name"], "href": f"/opds/v2/smart-shelves/{r['id']}", "type": OPDS2_CT, "numberOfItems": r["count"]}
        for r in shelves
    ]
    return JSONResponse(opds.opds2_navigation_feed(items, _safe_self_url(request), title="Smart Shelves"), media_type=OPDS2_CT)


@router.get("/opds/v2/smart-shelves/{shelf_id}")
def opds2_smart_shelf_books(shelf_id: int, request: Request, page: int = 1, size: int = 50, user=UserDep):
    with db.conn() as con:
        row, rows, total, p, sz = _smart_shelf_books(con, user["id"], shelf_id, page, size)
    prev_url, next_url = _page_links(f"/opds/v2/smart-shelves/{shelf_id}", p, sz, total)
    doc = opds.opds2_catalog(rows, _safe_self_url(request), title=row["name"], total=total,
                             page=p, size=sz, next_url=next_url, prev_url=prev_url)
    return JSONResponse(doc, media_type=OPDS2_CT)


@router.get("/opds/v2/series")
def opds2_series(request: Request, user=UserDep):
    with db.conn() as con:
        rows = _series_rows(con, user["id"])
    items = [
        {"title": r["series"], "href": f"/opds/v2/series/{opds.url_quote(r['series'])}", "type": OPDS2_CT, "numberOfItems": r["c"]}
        for r in rows
    ]
    return JSONResponse(opds.opds2_navigation_feed(items, _safe_self_url(request), title="Series"), media_type=OPDS2_CT)


@router.get("/opds/v2/series/{series_name:path}")
def opds2_series_books(series_name: str, request: Request, page: int = 1, size: int = 50, user=UserDep):
    with db.conn() as con:
        rows, total, p, sz = _series_books(con, user["id"], series_name, page, size)
    prev_url, next_url = _page_links(f"/opds/v2/series/{opds.url_quote(series_name)}", p, sz, total)
    doc = opds.opds2_catalog(rows, _safe_self_url(request), title=series_name, total=total,
                             page=p, size=sz, next_url=next_url, prev_url=prev_url)
    return JSONResponse(doc, media_type=OPDS2_CT)


@router.get("/opds/v2/authors")
def opds2_authors(request: Request, user=UserDep):
    with db.conn() as con:
        authors = _author_entries(con, user["id"])
    items = [
        {"title": r["name"], "href": f"/opds/v2/authors/{opds.url_quote(r['name'])}", "type": OPDS2_CT, "numberOfItems": r["count"]}
        for r in authors
    ]
    return JSONResponse(opds.opds2_navigation_feed(items, _safe_self_url(request), title="Authors"), media_type=OPDS2_CT)


@router.get("/opds/v2/authors/{author_name:path}")
def opds2_author_books(author_name: str, request: Request, page: int = 1, size: int = 50, user=UserDep):
    with db.conn() as con:
        rows, total, p, sz = _author_books(con, user["id"], author_name, page, size)
    prev_url, next_url = _page_links(f"/opds/v2/authors/{opds.url_quote(author_name)}", p, sz, total)
    doc = opds.opds2_catalog(rows, _safe_self_url(request), title=author_name, total=total,
                             page=p, size=sz, next_url=next_url, prev_url=prev_url)
    return JSONResponse(doc, media_type=OPDS2_CT)
