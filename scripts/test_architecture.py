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
# Reading Activity and Notebook/Annotations.
ALLOWED_MCP_LAZY_FUNCS = {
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

# Transport-edge modules directly under app/ that may depend on FastAPI/Starlette/app.auth.
# Every other app/*.py and app/sources/*.py module is auto-discovered as a pure domain module.
TRANSPORT_EDGE_MODULES = {"__init__", "assets", "auth", "db", "main", "mcp_server", "oidc"}

# Pre-existing legacy cross-module private accesses inside app/ (shrink as modules expose public APIs).
ALLOWED_CROSS_MODULE_PRIVATE_ACCESS = {
    ("app/auth.py", "services._ITERATIONS"),
    ("app/broadcast.py", "kindle._smtp_config"),
    ("app/broadcast.py", "kindle._ascii_name"),
    ("app/routers/kobo.py", "oidc._is_trusted_proxy"),
    ("app/routers/kobo.py", "oidc._forwarded_proto"),
    ("app/routers/reader_tools.py", "ai._cfg"),
    ("app/routers/sharing.py", "auth._secret"),
}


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
        files = [
            p for p in sorted((ROOT / "app").glob("*.py"))
            if p.stem not in TRANSPORT_EDGE_MODULES
        ]
        files.extend(sorted((ROOT / "app" / "sources").glob("*.py")))
        return files

    def _domain_modules(self) -> list[str]:
        mods = [
            f"app.{p.stem}"
            for p in sorted((ROOT / "app").glob("*.py"))
            if p.stem not in TRANSPORT_EDGE_MODULES
        ]
        mods.append("app.sources")
        return mods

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

    def test_no_new_cross_module_private_access(self):
        violations: list[str] = []
        for path in sorted((ROOT / "app").rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            imported_mods: dict[str, str] = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    mod_short = mod.split(".")[-1] if mod else ""
                    if node.level > 0 or mod == "app" or mod.startswith("app."):
                        for alias in node.names:
                            if alias.name.startswith("_") and not alias.name.startswith("__"):
                                key = f"{mod_short}.{alias.name}" if mod_short else alias.name
                                if (rel, key) not in ALLOWED_CROSS_MODULE_PRIVATE_ACCESS:
                                    violations.append(f"{rel}:{node.lineno} imports private {key}")
                            elif node.level > 0 and not mod:
                                imported_mods[alias.asname or alias.name] = alias.name
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("app."):
                            imported_mods[alias.asname or alias.name.split(".")[-1]] = alias.name.split(".")[-1]
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr.startswith("_")
                    and not node.attr.startswith("__")
                    and isinstance(node.value, ast.Name)
                    and node.value.id in imported_mods
                ):
                    key = f"{imported_mods[node.value.id]}.{node.attr}"
                    if (rel, key) not in ALLOWED_CROSS_MODULE_PRIVATE_ACCESS:
                        violations.append(f"{rel}:{node.lineno} accesses private {key}")
        self.assertEqual(
            violations,
            [],
            "Cross-module private symbol accesses must use public APIs:\n" + "\n".join(violations),
        )

    def test_agents_md_context_pointers_exist(self):
        import re

        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        refs = sorted(set(re.findall(r"`((?:docs/agents/[^`]+|GLOSSARY)\.md)`", agents)))
        self.assertTrue(refs, "Expected AGENTS.md to reference steering markdown files")
        missing = [r for r in refs if not (ROOT / r).is_file()]
        self.assertEqual(missing, [], f"Broken AGENTS.md context pointers: {missing}")


if __name__ == "__main__":
    unittest.main()
