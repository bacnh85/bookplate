"""Architecture guardrail tests for module import boundaries."""
import ast
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
FORBIDDEN_TOP_LEVEL = {"fastapi", "starlette"}
FORBIDDEN_APP_SUBMODULES = {"routers", "services"}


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
        files = [ROOT / "app" / "reading_activity.py"]
        files.extend(sorted((ROOT / "app" / "sources").glob("*.py")))
        return files

    def test_no_forbidden_static_imports(self):
        violations: list[str] = []
        for path in self._domain_files():
            rel = path.relative_to(ROOT)
            for mod in _imported_modules(path):
                top = mod.lstrip(".").split(".")[0]
                if top in FORBIDDEN_TOP_LEVEL:
                    violations.append(f"{rel}: imports {mod}")
                if mod in {"app.routers", "app.services"} or mod.startswith(("app.routers.", "app.services.")):
                    violations.append(f"{rel}: imports {mod}")
                if mod.startswith(".") and top in FORBIDDEN_APP_SUBMODULES:
                    violations.append(f"{rel}: imports {mod}")
        self.assertEqual(violations, [], f"Domain import boundary violations:\n" + "\n".join(violations))

    def test_no_transitive_fastapi_or_services_on_import(self):
        for mod_name in ("app.reading_activity", "app.sources"):
            code = (
                "import sys\n"
                f"import {mod_name}\n"
                "bad = [m for m in ('fastapi', 'starlette', 'app.services') if m in sys.modules]\n"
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


if __name__ == "__main__":
    unittest.main()
