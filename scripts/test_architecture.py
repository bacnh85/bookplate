"""Architecture guardrail tests for module import boundaries and shared seams."""
import ast
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
FORBIDDEN_TOP_LEVEL = {"fastapi", "starlette"}
FORBIDDEN_APP_SUBMODULES = {"routers", "auth"}

# Intentional cross-router transport-edge helper imports: (importer_stem, target_stem, symbol).
ALLOWED_ROUTER_IMPORTS: set[tuple[str, str, str]] = {
    ("kobo", "journal", "journal"),
    ("koreader", "journal", "journal"),
}

# Functions in app/mcp_server.py still pending separate out-of-scope specs:
# Reading Activity, Book Ingestion/Metadata/Cover mutations, and Notebook/Annotations.
ALLOWED_MCP_LAZY_FUNCS = {
    "_mcp_max_upload_bytes",
    "remetadata",
    "refetch_cover",
    "update_book",
    "upload_book",
    "search_metadata_candidates",
    "apply_metadata",
    "set_book_locks",
    "update_book_journal",
    "get_reading_stats",
    "list_annotations",
    "create_annotation",
    "delete_annotation",
    "export_annotations",
    "update_annotation",
    "update_reading_progress",
    "get_reading_goals",
    "set_reading_goals",
    "list_read_logs",
    "add_read_log",
    "delete_read_log",
    "search_notebook",
    "list_notebook_tags",
    "link_external_highlights",
    "list_vocab",
    "save_vocab",
    "delete_vocab",
    "get_daily_review",
    "submit_review",
}

ALLOWED_API_TOKEN_FILES = {"app/auth.py", "app/db.py"}
ALLOWED_API_TOKEN_MAIN_FUNCS = {"token_create", "token_list", "token_delete"}


def _imported_modules(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level
            mods.add(f"{prefix}{node.module or ''}")
    return mods


class TestDomainImportBoundaries(unittest.TestCase):
    def _domain_files(self) -> list[pathlib.Path]:
        candidates = [
            ROOT / "app" / "errors.py",
            ROOT / "app" / "services.py",
            ROOT / "app" / "library.py",
            ROOT / "app" / "collections.py",
            ROOT / "app" / "sharing.py",
            ROOT / "app" / "download_queue.py",
            ROOT / "app" / "kindle.py",
            ROOT / "app" / "reading_activity.py",
        ]
        files = [p for p in candidates if p.exists()]
        files.extend(sorted((ROOT / "app" / "sources").glob("*.py")))
        return files

    def _domain_modules(self) -> list[str]:
        candidates = [
            "app.errors",
            "app.services",
            "app.library",
            "app.collections",
            "app.sharing",
            "app.download_queue",
            "app.kindle",
            "app.reading_activity",
            "app.sources",
        ]
        return candidates

    def test_no_forbidden_static_imports_in_domain_modules(self):
        violations: list[str] = []
        for path in self._domain_files():
            rel = path.relative_to(ROOT)
            for mod in _imported_modules(path):
                top = mod.lstrip(".").split(".")[0]
                if top in FORBIDDEN_TOP_LEVEL:
                    violations.append(f"{rel}: imports {mod}")
                if mod in {"app.routers", "app.auth"} or mod.startswith(("app.routers.", "app.auth.")):
                    violations.append(f"{rel}: imports {mod}")
                if mod.startswith(".") and top in FORBIDDEN_APP_SUBMODULES:
                    violations.append(f"{rel}: imports {mod}")
        self.assertEqual(violations, [], "Domain import boundary violations:\n" + "\n".join(violations))

    def test_no_transitive_transport_deps_on_domain_import(self):
        for mod_name in self._domain_modules():
            code = (
                "import sys\n"
                f"import {mod_name}\n"
                "bad = [m for m in ('fastapi', 'starlette', 'app.auth') if m in sys.modules]\n"
                "assert not bad, bad\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", code],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, f"Importing {mod_name} leaked transport deps:\n{proc.stdout}")

    def test_no_sideways_router_imports(self):
        violations: list[str] = []
        for path in sorted((ROOT / "app" / "routers").glob("*.py")):
            if path.name == "__init__.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    target = None
                    if node.level == 1 and node.module:
                        target = node.module.split(".")[0]
                    elif node.level == 0 and node.module and node.module.startswith("app.routers."):
                        target = node.module.split(".")[2]
                    elif node.level == 1 and not node.module:
                        # e.g. `from . import journal as journal_router`
                        for alias in node.names:
                            if (path.stem, alias.name, alias.name) not in ALLOWED_ROUTER_IMPORTS:
                                violations.append(
                                    f"app/routers/{path.name}: imports sibling router {alias.name}"
                                )
                        continue
                    if target:
                        for alias in node.names:
                            if (path.stem, target, alias.name) not in ALLOWED_ROUTER_IMPORTS:
                                violations.append(
                                    f"app/routers/{path.name}: imports {alias.name} from sibling router {target}"
                                )
        self.assertEqual(violations, [], "Sideways router import violations:\n" + "\n".join(violations))

    def test_single_api_token_lookup_seam(self):
        violations: list[str] = []
        for path in sorted((ROOT / "app").rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel in ALLOWED_API_TOKEN_FILES:
                continue
            src = path.read_text(encoding="utf-8")
            if "api_tokens" not in src:
                continue
            if rel == "app/main.py":
                tree = ast.parse(src, filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if node.name in ALLOWED_API_TOKEN_MAIN_FUNCS:
                            continue
                        seg = ast.get_source_segment(src, node) or ""
                        if "api_tokens" in seg:
                            violations.append(f"{rel}:{node.name} references api_tokens")
            else:
                violations.append(f"{rel} references api_tokens directly; use auth.resolve_api_token")
        self.assertEqual(violations, [], "Duplicate api_tokens lookup violations:\n" + "\n".join(violations))

    def test_mcp_lazy_and_http_model_imports_stay_within_allowlist(self):
        path = ROOT / "app" / "mcp_server.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        violations: list[str] = []
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name in {"_lazy", "_lazy_mod"} or node.name in ALLOWED_MCP_LAZY_FUNCS:
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in {"_lazy", "_lazy_mod"}:
                    violations.append(f"app/mcp_server.py:{node.name} calls {sub.func.id}()")
                if isinstance(sub, ast.ImportFrom):
                    mod = sub.module or ""
                    if (sub.level == 1 and (mod == "main" or mod.startswith("routers."))) or (
                        sub.level == 0 and (mod == "app.main" or mod.startswith("app.routers."))
                    ):
                        violations.append(f"app/mcp_server.py:{node.name} imports from {mod}")
        self.assertEqual(
            violations,
            [],
            "Migrated MCP tools must call domain modules directly:\n" + "\n".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
