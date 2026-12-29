"""Architecture guardrail tests for module import boundaries and shared seams."""
import ast
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
FORBIDDEN_TOP_LEVEL = {"fastapi", "starlette"}
FORBIDDEN_APP_SUBMODULES = {"routers", "auth"}

# Intentional cross-router transport-edge helper imports: (importer_stem, target_stem, symbol).
ALLOWED_ROUTER_IMPORTS: set[tuple[str, str, str]] = {
    ("kobo", "journal", "journal"),
    ("koreader", "journal", "journal"),
}

ALLOWED_MCP_LAZY_FUNCS: set[str] = set()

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

# Pre-existing legacy private app.* accesses inside scripts/test_*.py (shrink as tests move to public seams).
ALLOWED_TEST_PRIVATE_ACCESS = {
    ("scripts/test_admin.py", "auth._secret"),
    ("scripts/test_admin.py", "auth._user_from_basic"),
    ("scripts/test_admin.py", "main._set_status"),
    ("scripts/test_ai.py", "ai._cfg"),
    ("scripts/test_ai.py", "main._AI_RATE"),
    ("scripts/test_ai.py", "main._ai_throttle"),
    ("scripts/test_book_source_seam.py", "main._run_job"),
    ("scripts/test_domain_errors_and_auth.py", "auth._user_from_basic"),
    ("scripts/test_domain_errors_and_auth.py", "koreader._koreader_user"),
    ("scripts/test_domain_errors_and_auth.py", "mcp_server._tool_user"),
    ("scripts/test_libgen.py", "libgen._is_blocked"),
    ("scripts/test_linearize.py", "main._LIN_FAILED"),
    ("scripts/test_linearize.py", "main._LIN_FAIL_TTL"),
    ("scripts/test_notebook.py", "ai._run_tool"),
    ("scripts/test_oidc.py", "auth._user_from_basic"),
    ("scripts/test_oidc.py", "oidc._discovery_cache"),
    ("scripts/test_oidc.py", "oidc._states"),
    ("scripts/test_phase2.py", "storage._LIN_LOCKS"),
    ("scripts/test_phase2.py", "storage._MAX_LIN_LOCKS"),
    ("scripts/test_phase2.py", "storage._get_lin_lock"),
    ("scripts/test_security.py", "auth._user_from_basic"),
    ("scripts/test_security.py", "oidc._states"),
    ("scripts/test_zlibrary.py", "db._seed_zlib_accounts"),
}


def _find_private_accesses(
    paths: list[pathlib.Path],
    *,
    allowlist: set[tuple[str, str]],
    include_relative: bool,
) -> tuple[list[str], set[tuple[str, str]]]:
    violations: list[str] = []
    used_allowlist: set[tuple[str, str]] = set()
    for path in paths:
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imported_mods: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                mod_short = mod.split(".")[-1] if mod else ""
                in_scope = (include_relative and node.level > 0) or mod == "app" or mod.startswith("app.")
                if in_scope:
                    for alias in node.names:
                        if alias.name.startswith("_") and not alias.name.startswith("__"):
                            key = f"{mod_short}.{alias.name}" if mod_short else alias.name
                            if (rel, key) in allowlist:
                                used_allowlist.add((rel, key))
                            else:
                                violations.append(f"{rel}:{node.lineno} imports private {key}")
                        elif (include_relative and node.level > 0 and not mod) or (
                            not include_relative and mod in {"app", "app.routers", "app.sources"}
                        ):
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
                if (rel, key) in allowlist:
                    used_allowlist.add((rel, key))
                else:
                    violations.append(f"{rel}:{node.lineno} accesses private {key}")
    return violations, used_allowlist


def _invalid_samples_for_field(field_info) -> list[tuple[str, object]]:
    """Synthesize out-of-bounds values from Pydantic v2 FieldInfo metadata."""
    import annotated_types

    samples: list[tuple[str, object]] = []
    for meta in getattr(field_info, "metadata", ()):
        if isinstance(meta, annotated_types.MaxLen):
            samples.append((f"max_length={meta.max_length}", "a" * (meta.max_length + 1)))
        elif isinstance(meta, annotated_types.MinLen) and meta.min_length >= 1:
            samples.append((f"min_length={meta.min_length}", ""))
        elif isinstance(meta, annotated_types.Ge):
            samples.append((f"ge={meta.ge}", meta.ge - 1))
        elif isinstance(meta, annotated_types.Le):
            samples.append((f"le={meta.le}", meta.le + 1))
        else:
            pat = getattr(meta, "pattern", None)
            if pat is not None:
                samples.append((f"pattern={pat}", "__invalid__"))
            max_len = getattr(meta, "max_length", None)
            if max_len is not None:
                samples.append((f"max_length={max_len}", "a" * (max_len + 1)))
            min_len = getattr(meta, "min_length", None)
            if min_len is not None and min_len >= 1:
                samples.append((f"min_length={min_len}", ""))
    return samples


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
            if node.name in {"_lazy", "_lazy_mod"}:
                violations.append(f"app/mcp_server.py defines forbidden lazy helper {node.name}")
                continue
            if node.name in ALLOWED_MCP_LAZY_FUNCS:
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
        violations, used = _find_private_accesses(
            sorted((ROOT / "app").rglob("*.py")),
            allowlist=ALLOWED_CROSS_MODULE_PRIVATE_ACCESS,
            include_relative=True,
        )
        self.assertEqual(
            violations,
            [],
            "Cross-module private symbol accesses must use public APIs:\n" + "\n".join(violations),
        )
        stale = sorted(ALLOWED_CROSS_MODULE_PRIVATE_ACCESS - used)
        self.assertEqual(
            stale,
            [],
            "Remove stale ALLOWED_CROSS_MODULE_PRIVATE_ACCESS entries:\n"
            + "\n".join(f"{f}: {sym}" for f, sym in stale),
        )

    def test_no_new_test_private_access(self):
        violations, used = _find_private_accesses(
            sorted((ROOT / "scripts").glob("test_*.py")),
            allowlist=ALLOWED_TEST_PRIVATE_ACCESS,
            include_relative=False,
        )
        self.assertEqual(
            violations,
            [],
            "New test private app.* accesses must use public seams:\n" + "\n".join(violations),
        )
        stale = sorted(ALLOWED_TEST_PRIVATE_ACCESS - used)
        self.assertEqual(
            stale,
            [],
            "Remove stale ALLOWED_TEST_PRIVATE_ACCESS entries:\n"
            + "\n".join(f"{f}: {sym}" for f, sym in stale),
        )

    def test_no_stale_ruff_per_file_ignores(self):
        cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        ignores = cfg.get("tool", {}).get("ruff", {}).get("lint", {}).get("per-file-ignores", {})
        ruff_bin = pathlib.Path(sys.executable).parent / "ruff"
        ruff = str(ruff_bin) if ruff_bin.is_file() else shutil.which("ruff")
        self.assertTrue(ruff, "ruff executable not found")
        stale: list[str] = []
        for rel_path, rules in sorted(ignores.items()):
            target = ROOT / rel_path
            self.assertTrue(target.is_file(), f"pyproject.toml per-file-ignore targets missing file: {rel_path}")
            for rule in rules:
                proc = subprocess.run(
                    [ruff, "check", "--isolated", "--select", rule, str(target)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                if proc.returncode == 0:
                    stale.append(f"{rel_path} [{rule}]")
        self.assertEqual(stale, [], "Remove stale pyproject.toml per-file-ignores entries:\n" + "\n".join(stale))

    def test_pure_domain_exceptions_subclass_domain_error(self):
        import importlib
        import inspect
        from app import errors

        allowed = {
            ("app/ai.py", "AIUnavailable"),
            ("app/kindle.py", "KindleError"),
            ("app/sources/__init__.py", "SourceError"),
            ("app/sources/__init__.py", "SourceConfigError"),
            ("app/sources/__init__.py", "SourceUnavailable"),
            ("app/sources/__init__.py", "SourceQuotaExhausted"),
            ("app/sources/zlibrary.py", "_AccountAuthError"),
        }
        violations: list[str] = []
        for path in self._domain_files():
            rel = path.relative_to(ROOT).as_posix()
            if rel == "app/errors.py":
                continue
            mod_name = rel[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[:-9]
            mod = importlib.import_module(mod_name)
            for name, obj in inspect.getmembers(mod, inspect.isclass):
                if obj.__module__ != mod.__name__ or not issubclass(obj, Exception):
                    continue
                if not issubclass(obj, errors.DomainError) and (rel, name) not in allowed:
                    violations.append(f"{rel}: {name} must subclass app.errors.DomainError")
        self.assertEqual(
            violations,
            [],
            "Pure domain exception classes must subclass DomainError:\n" + "\n".join(violations),
        )

    def test_mcp_bypassed_pydantic_bounds_enforced_in_domain(self):
        from app import db, errors, notebook, reading_activity, sharing
        from app.routers import goals as goals_router, journal as journal_router, notebook as notebook_router, sharing as sharing_router

        with tempfile.TemporaryDirectory(prefix="bookplate-arch-test-") as tmp:
            tmp_path = pathlib.Path(tmp)
            orig_data_dir, orig_db_path = db.DATA_DIR, db.DB_PATH
            db.DATA_DIR = tmp_path
            db.DB_PATH = tmp_path / "ebook.db"
            try:
                from app import main
            finally:
                db.DATA_DIR, db.DB_PATH = orig_data_dir, orig_db_path

        pairs = [
            (main.AnnotationReq, notebook.create_annotation, {"user_id": 1, "book_id": 1, "cfi": "epubcfi(/6/2)"}),
            (main.AnnotationPatch, notebook.update_annotation, {"user_id": 1, "annotation_id": 1}),
            (notebook_router.VocabCreateReq, notebook.save_vocab, {"user_id": 1, "word": "alpha"}),
            (notebook_router.VocabPatchReq, notebook.update_vocab, {"user_id": 1, "vocab_id": 1}),
            (notebook_router.ReviewSettingsReq, notebook.update_review_settings, {"user_id": 1}),
            (
                notebook_router.ReviewSubmitReq,
                notebook.submit_review,
                {"user_id": 1, "item_type": "highlight", "item_id": 1, "action": "keep"},
            ),
            (sharing_router.PublicLinkReq, sharing.create_public_link, {"user_id": 1, "target_type": "book", "target_id": 1}),
            (main.ProgressReq, reading_activity.record_progress, {"user_id": 1, "book_id": 1, "pct": 10}),
            (main.BookMetaReq, reading_activity.update_book_meta, {"user_id": 1, "book_id": 1}),
            (goals_router.GoalsReq, reading_activity.set_reading_goals, {"user_id": 1, "yearly_books": 10, "daily_minutes": 15}),
            (journal_router.ReadLogReq, reading_activity.create_read_log, {"user_id": 1, "book_id": 1}),
            (journal_router.ReadLogPatchReq, reading_activity.update_read_log, {"user_id": 1, "book_id": 1, "log_id": 1}),
        ]

        def _forbid_db(*_args, **_kwargs):
            raise AssertionError("DB accessed before validating bounded input")

        failures: list[str] = []
        with patch.object(db, "conn", side_effect=_forbid_db):
            for model_cls, domain_fn, base_kwargs in pairs:
                for field_name, field_info in model_cls.model_fields.items():
                    for label, bad_val in _invalid_samples_for_field(field_info):
                        kwargs = dict(base_kwargs)
                        kwargs[field_name] = bad_val
                        try:
                            domain_fn(**kwargs)
                        except errors.ValidationError:
                            continue
                        except Exception as exc:  # noqa: BLE001
                            failures.append(
                                f"{model_cls.__name__}.{field_name} ({label}) -> "
                                f"{domain_fn.__name__} raised {type(exc).__name__}: {exc}"
                            )
                        else:
                            failures.append(
                                f"{model_cls.__name__}.{field_name} ({label}) -> "
                                f"{domain_fn.__name__} accepted out-of-bounds value"
                            )
        self.assertEqual(
            failures,
            [],
            "Domain functions bypassed by MCP must enforce paired Pydantic bounds before DB access:\n"
            + "\n".join(failures),
        )

    def test_agents_md_context_pointers_exist(self):
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        refs = sorted(set(re.findall(r"`((?:docs/agents/[^`]+|GLOSSARY)\.md)`", agents)))
        self.assertTrue(refs, "Expected AGENTS.md to reference steering markdown files")
        missing = [r for r in refs if not (ROOT / r).is_file()]
        self.assertEqual(missing, [], f"Broken AGENTS.md context pointers: {missing}")


if __name__ == "__main__":
    unittest.main()
