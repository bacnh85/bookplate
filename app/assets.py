"""Server-side Asset Delivery with stat-cached transitive fingerprinting."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

from starlette.responses import FileResponse, PlainTextResponse, Response

_CONTENT_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".webmanifest": "application/manifest+json",
    ".woff2": "font/woff2",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".json": "application/json",
}

_HTML_TOKEN_RE = re.compile(
    r"(?P<comment><!--[\s\S]*?-->)"
    r"|(?P<script><script\b[^>]*>)(?P<script_body>.*?)(?P<script_end></script>)"
    r"|(?P<style><style\b[^>]*>)(?P<style_body>.*?)(?P<style_end></style>)"
    r"|(?P<link><link\b[^>]*>)",
    re.DOTALL | re.IGNORECASE,
)
_SRC_ATTR_RE = re.compile(r"""(\bsrc\s*=\s*)(["'])([^"']+)\2""", re.IGNORECASE)
_HREF_ATTR_RE = re.compile(r"""(\bhref\s*=\s*)(["'])([^"']+)\2""", re.IGNORECASE)
_CSS_URL_RE = re.compile(
    r"""(?P<comment>/\*[\s\S]*?\*/)"""
    r"""|(?P<pre>\burl\s*\(\s*)(?:(?P<q>['"])(?P<qurl>[^'"]+)(?P=q)|(?P<uurl>[^'"\s)]+))(?P<post>\s*\))""",
    re.IGNORECASE,
)

_JS_TOKEN_RE = re.compile(
    r"(?P<block>/\*[\s\S]*?\*/)"
    r"|(?P<line>//[^\n]*)"
    r'|(?P<str>"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`[^`\\]*(?:\\.[^`\\]*)*`)'
    r"|(?P<dyn_pre>(?<![.\w$])import\s*\(\s*)(?P<dyn_q>['\"])(?P<dyn_spec>[^'\"\n]+)(?P=dyn_q)(?P<dyn_post>\s*\))"
    r"|(?P<side_pre>(?<![.\w$])import\s+)(?P<side_q>['\"])(?P<side_spec>[^'\"\n]+)(?P=side_q)"
    r"|(?P<from_pre>(?<![.\w$])from\s+)(?P<from_q>['\"])(?P<from_spec>[^'\"\n]+)(?P=from_q)"
)

_HASH_CHUNK_BYTES = 65536

_SW_VERSION_RE = re.compile(r"""(const\s+VERSION\s*=\s*)(['"])([^'"]*)\2(\s*;)""")
_SW_SHELL_RE = re.compile(r"(const\s+SHELL\s*=\s*\[)(.*?)(\]\s*;)", re.DOTALL)
_SW_ENTRY_RE = re.compile(r"""['"]([^'"]+)['"]""")


@dataclass(slots=True)
class _RawEntry:
    stat: tuple[int, int]
    digest: str


@dataclass(slots=True)
class _RenderedEntry:
    stat: tuple[int, int]
    dep_hashes: dict[str, str]
    body: bytes
    digest: str


_OFFLINE_EXTRA_SHELL_PATHS = (
    "fonts/Literata-VF-viet.woff2",
    "fonts/Literata-Italic-VF-viet.woff2",
    "foliate-js/view.js",
    "foliate-js/epub.js",
    "foliate-js/epubcfi.js",
    "foliate-js/pdf.js",
    "foliate-js/comic-book.js",
    "foliate-js/mobi.js",
    "foliate-js/fb2.js",
    "foliate-js/fixed-layout.js",
    "foliate-js/paginator.js",
    "foliate-js/progress.js",
    "foliate-js/overlayer.js",
    "foliate-js/text-walker.js",
    "foliate-js/search.js",
    "foliate-js/tts.js",
    "foliate-js/footnotes.js",
    "foliate-js/sanitize.js",
    "foliate-js/vendor/fflate.js",
    "foliate-js/vendor/zip.js",
    "foliate-js/vendor/pdfjs/pdf.mjs",
    "foliate-js/vendor/pdfjs/pdf.worker.mjs",
    "foliate-js/vendor/pdfjs/text_layer_builder.css",
    "foliate-js/vendor/pdfjs/annotation_layer_builder.css",
)


@dataclass(slots=True)
class _SwEntry:
    stat: tuple[int, int]
    js_files: tuple[tuple[str, tuple[int, int]], ...]
    dep_hashes: dict[str, str]
    body: bytes
    digest: str


def _stat_key(path: Path) -> tuple[int, int]:
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)


def _sha256_short(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def _sha256_file_short(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_HASH_CHUNK_BYTES):
            h.update(chunk)
    return h.hexdigest()[:12]


def _content_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _CONTENT_TYPES:
        return _CONTENT_TYPES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _if_none_match_matches(header_value: str, etag: str) -> bool:
    if not header_value:
        return False
    for raw in header_value.split(","):
        token = raw.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token == etag:
            return True
    return False


class AssetDelivery:
    """ASGI static asset server with stat-cached transitive content hashing."""

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory).resolve()
        self._raw_cache: dict[str, _RawEntry] = {}
        self._rendered_cache: dict[str, _RenderedEntry] = {}
        self._sw_cache: _SwEntry | None = None

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return

        method = scope.get("method", "GET").upper()
        if method not in ("GET", "HEAD"):
            resp = PlainTextResponse(
                "Method Not Allowed",
                status_code=405,
                headers={"Allow": "GET, HEAD"},
            )
            await resp(scope, receive, send)
            return

        resolved = self._resolve_request_path(scope.get("path", "/"))
        if resolved is None:
            resp = PlainTextResponse("Not Found", status_code=404)
            await resp(scope, receive, send)
            return

        rel_posix, file_path = resolved
        qs = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        requested_v = qs.get("v", [None])[0]

        media_type = _content_type(file_path)
        body: bytes | None = None
        ext = file_path.suffix.lower()
        if rel_posix == "sw.js":
            digest, body = self._render_sw()
        elif ext == ".html":
            digest, body, _ = self._render_html(rel_posix, frozenset())
        elif ext == ".js":
            digest, body, _ = self._render_js(rel_posix, frozenset())
        else:
            digest = self._raw_hash(rel_posix)

        is_no_cache_path = ext == ".html" or rel_posix == "sw.js"
        if not is_no_cache_path and requested_v == digest:
            cache_control = "public, max-age=31536000, immutable"
        else:
            cache_control = "no-cache"

        etag = f'"{digest}"'
        headers = {
            "Cache-Control": cache_control,
            "ETag": etag,
        }

        if_none_match = ""
        for k, v in scope.get("headers", ()):
            if k.lower() == b"if-none-match":
                if_none_match = v.decode("latin-1")
                break

        if _if_none_match_matches(if_none_match, etag):
            resp = Response(status_code=304, headers=headers)
            await resp(scope, receive, send)
            return

        if body is not None:
            headers["Content-Length"] = str(len(body))
            resp = Response(
                content=b"" if method == "HEAD" else body,
                status_code=200,
                media_type=media_type,
                headers=headers,
            )
            await resp(scope, receive, send)
            return

        resp = FileResponse(
            path=file_path,
            media_type=media_type,
            headers=headers,
        )
        await resp(scope, receive, send)

    def _resolve_request_path(self, raw_path: str) -> tuple[str, Path] | None:
        if "\x00" in raw_path:
            return None
        rel = raw_path.lstrip("/")
        try:
            candidate = (self.directory / rel).resolve()
        except (OSError, ValueError):
            return None
        if not candidate.is_relative_to(self.directory):
            return None
        if candidate.is_dir():
            candidate = (candidate / "index.html").resolve()
            if not candidate.is_relative_to(self.directory):
                return None
        if not candidate.is_file():
            return None
        return candidate.relative_to(self.directory).as_posix(), candidate

    def _resolve_local_target(self, current_dir: str, path_part: str) -> str | None:
        if not path_part or "\x00" in path_part:
            return None
        if path_part.startswith("/"):
            norm = posixpath.normpath(path_part.lstrip("/"))
        elif path_part.startswith("./") or path_part.startswith("../"):
            norm = posixpath.normpath(posixpath.join(current_dir, path_part))
        else:
            return None
        if norm in ("", ".") or norm.startswith("..") or norm == "api" or norm.startswith("api/"):
            return None
        try:
            candidate = (self.directory / norm).resolve()
        except (OSError, ValueError):
            return None
        if not candidate.is_relative_to(self.directory) or not candidate.is_file():
            return None
        return candidate.relative_to(self.directory).as_posix()

    def _raw_hash(self, rel_posix: str) -> str:
        path = self.directory / rel_posix
        stat_key = _stat_key(path)
        cached = self._raw_cache.get(rel_posix)
        if cached is not None and cached.stat == stat_key:
            return cached.digest
        digest = _sha256_file_short(path)
        self._raw_cache[rel_posix] = _RawEntry(stat=stat_key, digest=digest)
        return digest

    def _asset_hash(self, rel_posix: str, visiting: frozenset[str]) -> tuple[str, bool]:
        if rel_posix in visiting:
            # Back-edges fall back to raw bytes; return saw_cycle=True so callers skip caching partial cycle results.
            return self._raw_hash(rel_posix), True
        ext = Path(rel_posix).suffix.lower()
        if ext == ".html":
            digest, _, saw_cycle = self._render_html(rel_posix, visiting)
            return digest, saw_cycle
        if ext == ".js" and rel_posix != "sw.js":
            digest, _, saw_cycle = self._render_js(rel_posix, visiting)
            return digest, saw_cycle
        return self._raw_hash(rel_posix), False

    def _stamp_url(
        self,
        spec: str,
        current_dir: str,
        visiting: frozenset[str],
        dep_hashes: dict[str, str],
    ) -> tuple[str, bool]:
        parts = urlsplit(spec)
        if parts.scheme or parts.netloc:
            return spec, False
        target = self._resolve_local_target(current_dir, parts.path)
        if target is None:
            return spec, False
        digest, saw_cycle = self._asset_hash(target, visiting)
        dep_hashes[target] = digest
        params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "v"]
        params.append(("v", digest))
        stamped = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))
        return stamped, saw_cycle

    def _deps_valid(
        self,
        dep_hashes: dict[str, str],
        next_visiting: frozenset[str],
        *,
        reject_cyclic: bool = False,
    ) -> bool:
        for dep, expected_digest in dep_hashes.items():
            try:
                cur_digest, dep_saw_cycle = self._asset_hash(dep, next_visiting)
            except OSError:
                return False
            if (reject_cyclic and dep_saw_cycle) or cur_digest != expected_digest:
                return False
        return True

    def _is_cache_valid(self, rel_posix: str, stat_key: tuple[int, int]) -> _RenderedEntry | None:
        cached = self._rendered_cache.get(rel_posix)
        if cached is None or cached.stat != stat_key:
            return None
        if not self._deps_valid(cached.dep_hashes, frozenset({rel_posix})):
            return None
        return cached

    def _render_html(self, rel_posix: str, visiting: frozenset[str]) -> tuple[str, bytes, bool]:
        path = self.directory / rel_posix
        stat_key = _stat_key(path)
        cached = self._is_cache_valid(rel_posix, stat_key)
        if cached is not None:
            return cached.digest, cached.body, False

        current_dir = posixpath.dirname(rel_posix)
        next_visiting = visiting | {rel_posix}
        src = path.read_text(encoding="utf-8")
        dep_hashes: dict[str, str] = {}
        saw_cycle = False

        def rewrite_attr(attr_re: re.Pattern[str], tag: str) -> str:
            nonlocal saw_cycle

            def repl(am: re.Match[str]) -> str:
                nonlocal saw_cycle
                stamped, dep_saw_cycle = self._stamp_url(am.group(3), current_dir, next_visiting, dep_hashes)
                if dep_saw_cycle:
                    saw_cycle = True
                return f"{am.group(1)}{am.group(2)}{stamped}{am.group(2)}"

            return attr_re.sub(repl, tag)

        def rewrite_style_urls(style_body: str) -> str:
            nonlocal saw_cycle

            def repl(cm: re.Match[str]) -> str:
                nonlocal saw_cycle
                if cm.group("comment") is not None:
                    return cm.group("comment")
                q = cm.group("q") or ""
                spec = cm.group("qurl") if cm.group("qurl") is not None else cm.group("uurl")
                stamped, dep_saw_cycle = self._stamp_url(spec, current_dir, next_visiting, dep_hashes)
                if dep_saw_cycle:
                    saw_cycle = True
                return f"{cm.group('pre')}{q}{stamped}{q}{cm.group('post')}"

            return _CSS_URL_RE.sub(repl, style_body)

        def token_repl(m: re.Match[str]) -> str:
            if m.group("comment") is not None:
                return m.group("comment")
            if m.group("script") is not None:
                open_tag = rewrite_attr(_SRC_ATTR_RE, m.group("script"))
                return open_tag + m.group("script_body") + m.group("script_end")
            if m.group("style") is not None:
                return m.group("style") + rewrite_style_urls(m.group("style_body")) + m.group("style_end")
            return rewrite_attr(_HREF_ATTR_RE, m.group("link"))

        body = _HTML_TOKEN_RE.sub(token_repl, src).encode("utf-8")
        digest = _sha256_short(body)
        # Skip caching cyclic renders whose back-edges used raw hashes rather than transitive digests.
        if not saw_cycle:
            self._rendered_cache[rel_posix] = _RenderedEntry(
                stat=stat_key,
                dep_hashes=dep_hashes,
                body=body,
                digest=digest,
            )
        return digest, body, saw_cycle

    def _render_js(self, rel_posix: str, visiting: frozenset[str]) -> tuple[str, bytes, bool]:
        path = self.directory / rel_posix
        stat_key = _stat_key(path)
        if not visiting:
            cached = self._is_cache_valid(rel_posix, stat_key)
            if cached is not None:
                return cached.digest, cached.body, False
        else:
            # Reuse cached non-cyclic entry when all its deps still match and don't loop back
            cached = self._rendered_cache.get(rel_posix)
            if (
                cached is not None
                and cached.stat == stat_key
                and not (visiting & cached.dep_hashes.keys())
                and self._deps_valid(cached.dep_hashes, visiting | {rel_posix}, reject_cyclic=True)
            ):
                return cached.digest, cached.body, False

        current_dir = posixpath.dirname(rel_posix)
        next_visiting = visiting | {rel_posix}
        src = path.read_text(encoding="utf-8")
        dep_hashes: dict[str, str] = {}
        saw_cycle = False

        def token_repl(m: re.Match[str]) -> str:
            nonlocal saw_cycle
            if m.group("block") is not None:
                return m.group("block")
            if m.group("line") is not None:
                return m.group("line")
            if m.group("str") is not None:
                return m.group("str")
            for prefix in ("dyn", "side", "from"):
                pre = m.group(f"{prefix}_pre")
                if pre is None:
                    continue
                q = m.group(f"{prefix}_q")
                stamped, dep_saw_cycle = self._stamp_url(
                    m.group(f"{prefix}_spec"), current_dir, next_visiting, dep_hashes
                )
                if dep_saw_cycle:
                    saw_cycle = True
                post = m.group("dyn_post") if prefix == "dyn" else ""
                return f"{pre}{q}{stamped}{q}{post}"
            return m.group(0)

        body = _JS_TOKEN_RE.sub(token_repl, src).encode("utf-8")
        digest = _sha256_short(body)
        # Skip caching cyclic renders whose back-edges used raw hashes rather than transitive digests.
        if not saw_cycle:
            self._rendered_cache[rel_posix] = _RenderedEntry(
                stat=stat_key,
                dep_hashes=dep_hashes,
                body=body,
                digest=digest,
            )
        return digest, body, saw_cycle

    def _list_js_helpers(self) -> tuple[tuple[str, tuple[int, int]], ...]:
        js_dir = self.directory / "js"
        if not js_dir.is_dir():
            return ()
        items: list[tuple[str, tuple[int, int]]] = []
        for p in sorted(js_dir.rglob("*.js")):
            if not p.is_file():
                continue
            try:
                resolved = p.resolve()
                if not resolved.is_relative_to(self.directory):
                    continue
                rel = resolved.relative_to(self.directory).as_posix()
                items.append((rel, _stat_key(resolved)))
            except OSError:
                continue
        items.sort(key=lambda pair: pair[0])
        return tuple(items)

    def _list_extra_shell_assets(self) -> tuple[tuple[str, tuple[int, int]], ...]:
        items: list[tuple[str, tuple[int, int]]] = []
        for rel in _OFFLINE_EXTRA_SHELL_PATHS:
            p = self.directory / rel
            if not p.is_file():
                continue
            try:
                resolved = p.resolve()
                if not resolved.is_relative_to(self.directory):
                    continue
                items.append((resolved.relative_to(self.directory).as_posix(), _stat_key(resolved)))
            except OSError:
                continue
        items.sort(key=lambda pair: pair[0])
        return tuple(items)

    def _render_sw(self) -> tuple[str, bytes]:
        sw_path = self.directory / "sw.js"
        sw_stat = _stat_key(sw_path)
        js_files = self._list_js_helpers() + self._list_extra_shell_assets()

        cached = self._sw_cache
        if (
            cached is not None
            and cached.stat == sw_stat
            and cached.js_files == js_files
            and self._deps_valid(cached.dep_hashes, frozenset({"sw.js"}))
        ):
            return cached.digest, cached.body

        src = sw_path.read_text(encoding="utf-8")
        shell_match = _SW_SHELL_RE.search(src)
        if shell_match is None:
            body = src.encode("utf-8")
            digest = _sha256_short(body)
            self._sw_cache = _SwEntry(stat=sw_stat, js_files=js_files, dep_hashes={}, body=body, digest=digest)
            return digest, body

        raw_entries = _SW_ENTRY_RE.findall(shell_match.group(2))
        rendered_shell: list[str] = []
        seen_keys: set[str] = set()
        dep_hashes: dict[str, str] = {}
        html_hashes: dict[str, str] = {}
        saw_cycle = False
        visiting = frozenset({"sw.js"})

        def add_html(entry_path: str) -> None:
            nonlocal saw_cycle
            if entry_path in seen_keys:
                return
            seen_keys.add(entry_path)
            rendered_shell.append(entry_path)
            target = "index.html" if entry_path == "/" else self._resolve_local_target("", entry_path)
            if target is not None and (self.directory / target).is_file():
                d, dep_saw_cycle = self._asset_hash(target, visiting)
                if dep_saw_cycle:
                    saw_cycle = True
                dep_hashes[target] = d
                html_hashes[target] = d

        for entry in raw_entries:
            parts = urlsplit(entry)
            ep = parts.path
            if ep == "/" or ep.lower().endswith(".html"):
                add_html(ep)
                continue
            target = self._resolve_local_target("", ep)
            if target is None:
                if ep.startswith("/js/"):
                    continue
                if entry not in seen_keys:
                    seen_keys.add(entry)
                    rendered_shell.append(entry)
                continue
            if target in seen_keys:
                continue
            seen_keys.add(target)
            stamped, dep_saw_cycle = self._stamp_url(entry, "", visiting, dep_hashes)
            if dep_saw_cycle:
                saw_cycle = True
            rendered_shell.append(stamped)

        for rel_js, _ in js_files:
            if rel_js in seen_keys:
                continue
            seen_keys.add(rel_js)
            stamped, dep_saw_cycle = self._stamp_url(f"/{rel_js}", "", visiting, dep_hashes)
            if dep_saw_cycle:
                saw_cycle = True
            rendered_shell.append(stamped)

        normalized_template = _SW_VERSION_RE.sub(r'\1""\4', src, count=1)
        version_payload = json.dumps(
            {
                "shell": rendered_shell,
                "html": sorted(html_hashes.items()),
                "template": normalized_template,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        version = f"bookplate-{_sha256_short(version_payload)}"

        shell_json = json.dumps(rendered_shell, indent=2)
        rendered = _SW_SHELL_RE.sub(lambda _m: f"const SHELL = {shell_json};", src, count=1)
        rendered = _SW_VERSION_RE.sub(lambda m: f'{m.group(1)}"{version}"{m.group(4)}', rendered, count=1)

        body = rendered.encode("utf-8")
        digest = _sha256_short(body)
        # Skip caching cyclic renders whose back-edges used raw hashes rather than transitive digests.
        if not saw_cycle:
            self._sw_cache = _SwEntry(
                stat=sw_stat,
                js_files=js_files,
                dep_hashes=dep_hashes,
                body=body,
                digest=digest,
            )
        return digest, body
