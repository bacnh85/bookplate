"""OPDS 1.2 Atom + OPDS 2.0 JSON feeds & OpenSearch description."""
from urllib.parse import quote
from xml.sax.saxutils import escape

MIME = {
    "pdf": "application/pdf", "epub": "application/epub+zip",
    "mobi": "application/x-mobipocket-ebook", "azw": "application/x-mobipocket-ebook",
    "azw3": "application/x-mobipocket-ebook", "prc": "application/x-mobipocket-ebook",
    "fb2": "application/fb2+xml", "cbz": "application/vnd.comicbook+zip",
}
COVER_MIME = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
    "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml",
}


def _attr(s) -> str:
    return escape(str(s or ""), {'"': "&quot;", "'": "&apos;"})


def opensearch_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">
  <ShortName>Bookplate</ShortName>
  <Description>Search Bookplate library</Description>
  <InputEncoding>UTF-8</InputEncoding>
  <OutputEncoding>UTF-8</OutputEncoding>
  <Url type="application/atom+xml;profile=opds-catalog" template="/opds?q={searchTerms}"/>
</OpenSearchDescription>"""


def navigation_feed(items: list[dict], self_url: str, *, title: str = "Bookplate",
                    search_url: str = "/opds/opensearch.xml") -> str:
    entries = []
    for it in items:
        entries.append(f"""
  <entry>
    <id>{escape(str(it["id"]))}</id>
    <title>{escape(str(it["title"]))}</title>
    <updated>2026-01-01T00:00:00Z</updated>
    <content type="text">{escape(str(it.get("summary") or ""))}</content>
    <link rel="subsection" href="{_attr(it['href'])}" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
  </entry>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opds="http://opds-spec.org/2010/catalog">
  <id>urn:bookplate:nav:{escape(self_url)}</id>
  <title>{escape(title)}</title>
  <updated>2026-01-01T00:00:00Z</updated>
  <link rel="self" href="{_attr(self_url)}" type="application/atom+xml;profile=opds-catalog;kind=navigation"/>
  <link rel="start" href="/opds/nav" type="application/atom+xml;profile=opds-catalog;kind=navigation"/>
  <link rel="search" href="{_attr(search_url)}" type="application/opensearchdescription+xml"/>
{''.join(entries)}
</feed>"""


def catalog(books, self_url: str, *, title: str = "My shelf",
            next_url: str = "", prev_url: str = "",
            search_url: str = "/opds/opensearch.xml") -> str:
    entries = []
    for b in books:
        mime = MIME.get(b["ext"], "application/octet-stream")
        authors = "".join(
            f"<author><name>{escape(a.strip())}</name></author>"
            for a in (b.get("authors") or "").split(",") if a.strip()
        )
        lang = f"<dc:language>{escape(str(b['language']))}</dc:language>" if b.get("language") else ""
        issued = f"<dcterms:issued>{escape(str(b['year']))}</dcterms:issued>" if b.get("year") else ""
        cover_link = (
            f'<link rel="http://opds-spec.org/image" href="/api/books/{b["id"]}/cover" '
            f'type="{COVER_MIME.get((b.get("cover_ext") or "").lower(), "image/jpeg")}"/>'
            if b.get("cover_ext") else ""
        )
        entries.append(f"""
  <entry>
    <id>urn:book:{escape(b['sha256'])}</id>
    <title>{escape(b['title'])}</title>
    {authors}
    <updated>{escape((b.get('created_at') or '').replace(' ', 'T'))}Z</updated>
    {lang}{issued}
    <summary type="text">{escape(((b.get('description') or b.get('categories') or ''))[:500])}</summary>
    {cover_link}
    <link rel="http://opds-spec.org/acquisition" href="/api/books/{b['id']}/file" type="{mime}"/>
  </entry>""")
    nav_links = [
        f'<link rel="self" href="{_attr(self_url)}" type="application/atom+xml;profile=opds-catalog"/>',
        '<link rel="start" href="/opds/nav" type="application/atom+xml;profile=opds-catalog;kind=navigation"/>',
        f'<link rel="search" href="{_attr(search_url)}" type="application/opensearchdescription+xml"/>',
    ]
    if prev_url:
        nav_links.append(f'<link rel="previous" href="{_attr(prev_url)}" type="application/atom+xml;profile=opds-catalog"/>')
    if next_url:
        nav_links.append(f'<link rel="next" href="{_attr(next_url)}" type="application/atom+xml;profile=opds-catalog"/>')
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opds="http://opds-spec.org/2010/catalog"
      xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/">
  <id>urn:ebook-manager:catalog:{escape(self_url)}</id>
  <title>{escape(title)}</title>
  <updated>2026-01-01T00:00:00Z</updated>
  {' '.join(nav_links)}
{''.join(entries)}
</feed>"""


def opds2_catalog(books, self_url: str, *, title: str = "My shelf", total: int = 0,
                  page: int = 1, size: int = 50, next_url: str = "", prev_url: str = "") -> dict:
    links = [
        {"rel": "self", "href": self_url, "type": "application/opds+json"},
        {"rel": "search", "href": "/opds/v2?q={query}", "type": "application/opds+json", "templated": True},
    ]
    if prev_url:
        links.append({"rel": "previous", "href": prev_url, "type": "application/opds+json"})
    if next_url:
        links.append({"rel": "next", "href": next_url, "type": "application/opds+json"})
    pubs = []
    for b in books:
        mime = MIME.get(b["ext"], "application/octet-stream")
        meta = {
            "@type": "http://schema.org/Book",
            "title": b["title"],
            "identifier": f"urn:book:{b['sha256']}",
        }
        authors = [a.strip() for a in (b.get("authors") or "").split(",") if a.strip()]
        if authors:
            meta["author"] = [{"name": a} for a in authors]
        if b.get("language"):
            meta["language"] = b["language"]
        if b.get("year"):
            meta["published"] = str(b["year"])
        if b.get("description"):
            meta["description"] = b["description"][:1000]
        if b.get("series"):
            col = {"name": b["series"]}
            if b.get("series_index") is not None:
                col["position"] = b["series_index"]
            meta["belongsTo"] = {"series": col}
        pub = {
            "metadata": meta,
            "links": [{
                "rel": "http://opds-spec.org/acquisition",
                "href": f"/api/books/{b['id']}/file",
                "type": mime,
            }],
        }
        if b.get("cover_ext"):
            pub["images"] = [{
                "href": f"/api/books/{b['id']}/cover",
                "type": COVER_MIME.get(b["cover_ext"].lower(), "image/jpeg"),
            }]
        pubs.append(pub)
    return {
        "metadata": {
            "title": title,
            "numberOfItems": total,
            "itemsPerPage": size,
            "currentPage": page,
        },
        "links": links,
        "navigation": [
            {"title": "All Books", "href": "/opds/v2", "type": "application/opds+json"},
            {"title": "Collections (OPDS 1.2)", "href": "/opds/collections", "type": "application/atom+xml;profile=opds-catalog"},
            {"title": "Series (OPDS 1.2)", "href": "/opds/series", "type": "application/atom+xml;profile=opds-catalog"},
            {"title": "Authors (OPDS 1.2)", "href": "/opds/authors", "type": "application/atom+xml;profile=opds-catalog"},
        ],
        "publications": pubs,
    }


def url_quote(s: str) -> str:
    return quote(s, safe="")
