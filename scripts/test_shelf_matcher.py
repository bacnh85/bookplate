#!/usr/bin/env python3
"""Pure in-memory unit tests for app/shelf_matcher.py (zero SQLite/DB setup).

Run: .venv/bin/python scripts/test_shelf_matcher.py
"""
import pathlib
import subprocess
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app import shelf_matcher  # noqa: E402


class IsbnHelpersTests(unittest.TestCase):
    def test_clean_isbn_normalizes_and_rejects_invalid_lengths(self):
        self.assertEqual(shelf_matcher.clean_isbn('="0-441-17271-7"'), "0441172717")
        self.assertEqual(shelf_matcher.clean_isbn("043942089x"), "043942089X")
        self.assertEqual(shelf_matcher.clean_isbn("978-0-441-17271-9"), "9780441172719")
        self.assertEqual(shelf_matcher.clean_isbn("12345"), "")
        self.assertEqual(shelf_matcher.clean_isbn("97804411727191"), "")
        self.assertEqual(shelf_matcher.clean_isbn(None), "")
        self.assertEqual(shelf_matcher.clean_isbn(""), "")

    def test_isbn13_to_10_conversion_and_check_digit_x(self):
        # Known-good Dune ISBN pair: 9780441172719 -> 0441172717
        self.assertEqual(shelf_matcher.isbn13_to_10("9780441172719"), "0441172717")
        # Known-good mod-11 check digit == 10 ('X'): 9780804429573 -> 080442957X
        self.assertEqual(shelf_matcher.isbn13_to_10("9780804429573"), "080442957X")
        # 979 prefix has no ISBN-10 equivalent
        self.assertIsNone(shelf_matcher.isbn13_to_10("9791234567896"))
        # Invalid lengths / non-digits
        self.assertIsNone(shelf_matcher.isbn13_to_10("0441172717"))
        self.assertIsNone(shelf_matcher.isbn13_to_10("97804411727XX"))

    def test_isbn_keys_expands_978_and_skips_invalid(self):
        self.assertEqual(shelf_matcher.isbn_keys("978-0-441-17271-9"), ["9780441172719", "0441172717"])
        self.assertEqual(shelf_matcher.isbn_keys("0441172717"), ["0441172717"])
        self.assertEqual(shelf_matcher.isbn_keys("9791234567896"), ["9791234567896"])
        self.assertEqual(shelf_matcher.isbn_keys("not-an-isbn"), [])


class AuthorHelpersTests(unittest.TestCase):
    def test_norm_author_variants_inverts_last_first(self):
        variants = shelf_matcher.norm_author_variants("Herbert, Frank")
        self.assertIn("herbert", variants)
        self.assertIn("frank herbert", variants)
        self.assertEqual(shelf_matcher.norm_author_variants(""), [])

    def test_norm_author_variants_inverts_only_on_comma(self):
        semi_variants = shelf_matcher.norm_author_variants("Frank Herbert; Brian Herbert")
        self.assertIn("frank herbert", semi_variants)
        self.assertNotIn("brian herbert frank herbert", semi_variants)
        amp_variants = shelf_matcher.norm_author_variants("Neil Gaiman & Terry Pratchett")
        self.assertIn("neil gaiman", amp_variants)
        self.assertNotIn("terry pratchett neil gaiman", amp_variants)

    def test_norm_author_variants_uses_primary_for_multi_author(self):
        variants = shelf_matcher.norm_author_variants("Frank Herbert; Brian Herbert; Kevin J. Anderson")
        self.assertIn("frank herbert", variants)
        self.assertNotIn("kevin j anderson", variants)

    def test_author_tokens_drops_short_tokens(self):
        self.assertEqual(shelf_matcher.author_tokens("Ursula K. Le Guin"), {"ursula", "le", "guin"})
        self.assertEqual(shelf_matcher.author_tokens(None), set())


class ShelfMatcherTests(unittest.TestCase):
    def test_zero_db_and_transport_dependencies(self):
        code = (
            "import sys\n"
            "import app.shelf_matcher\n"
            "bad = [m for m in ('sqlite3', 'app.db', 'app.services', 'fastapi', 'starlette', 'app.auth', 'app.routers') if m in sys.modules]\n"
            "assert not bad, bad\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=pathlib.Path(__file__).resolve().parent.parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_matches_isbn13_and_isbn10_bidirectionally(self):
        b10 = {"id": 1, "title": "Dune", "authors": "Frank Herbert", "isbn": "0441172717", "extra": "keep"}
        b13 = {"id": 2, "title": "Atomic Habits", "authors": "James Clear", "isbn": "9780735211292"}
        idx = shelf_matcher.build_shelf_index([b10, b13])

        # ISBN-13 import matches ISBN-10 shelf row (single string or list)
        m1 = shelf_matcher.match_book(idx, isbns="978-0-441-17271-9", title="Different Edition")
        self.assertIs(m1, b10)

        # ISBN-10 import matches ISBN-13 shelf row
        m2 = shelf_matcher.match_book(idx, isbns=["bad", "0735211299"], title="Atomic Habits (Hardcover)")
        self.assertIs(m2, b13)

    def test_matches_inverted_last_first_author(self):
        b1 = {"id": 1, "title": "Dune", "authors": "Frank Herbert", "isbn": ""}
        b2 = {"id": 2, "title": "Foundation", "authors": "Asimov, Isaac", "isbn": ""}
        idx = shelf_matcher.build_shelf_index([b1, b2])

        self.assertIs(shelf_matcher.match_book(idx, title="Dune (50th Anniversary)", authors="Herbert, Frank"), b1)
        self.assertIs(shelf_matcher.match_book(idx, title="Foundation", authors="Isaac Asimov"), b2)

    def test_matches_multi_author_token_overlap(self):
        b1 = {"id": 1, "title": "Leviathan Wakes", "authors": "James S. A. Corey", "isbn": ""}
        b2 = {"id": 2, "title": "Dune", "authors": "Frank Herbert; Brian Herbert", "isbn": ""}
        idx = shelf_matcher.build_shelf_index([b1, b2])

        self.assertIs(
            shelf_matcher.match_book(idx, title="Leviathan Wakes", authors="Daniel Abraham, James Corey"),
            b1,
        )
        self.assertIs(
            shelf_matcher.match_book(idx, title="Dune", authors="Brian Herbert"),
            b2,
        )

    def test_rejects_ambiguous_title_without_author_match(self):
        b1 = {"id": 1, "title": "The Awakening", "authors": "Kate Chopin", "isbn": ""}
        b2 = {"id": 2, "title": "The Awakening", "authors": "Nora Roberts", "isbn": ""}
        idx = shelf_matcher.build_shelf_index([b1, b2])

        # Empty author on ambiguous title -> None
        self.assertIsNone(shelf_matcher.match_book(idx, title="The Awakening", authors=""))
        # Mismatched author on ambiguous title -> None
        self.assertIsNone(shelf_matcher.match_book(idx, title="The Awakening", authors="Unknown Writer"))
        # Matching author resolves ambiguity
        self.assertIs(shelf_matcher.match_book(idx, title="The Awakening", authors="Chopin, Kate"), b1)
        self.assertIs(shelf_matcher.match_book(idx, title="The Awakening", authors="Nora Roberts"), b2)

    def test_unique_title_fallback_only_when_author_blank(self):
        b1 = {"id": 1, "title": "Meditations", "authors": "Marcus Aurelius", "isbn": ""}
        idx = shelf_matcher.build_shelf_index([b1])

        # Blank or whitespace author falls back to the unique title hit
        self.assertIs(shelf_matcher.match_book(idx, title="Meditations (Classic Edition)", authors=""), b1)
        self.assertIs(shelf_matcher.match_book(idx, title="Meditations", authors="   "), b1)
        # Non-empty mismatched author does NOT falsely link
        self.assertIsNone(shelf_matcher.match_book(idx, title="Meditations", authors="Rene Descartes"))

    def test_prefers_precomputed_norm_title_and_computes_when_missing(self):
        b1 = {"id": 1, "title": "Original", "norm_title": "custom folded title", "authors": "Alice", "isbn": ""}
        b2 = {"id": 2, "title": "No Norm (Vol 1)", "norm_title": "", "authors": "Bob", "isbn": ""}
        idx = shelf_matcher.build_shelf_index([b1, b2])

        self.assertIs(shelf_matcher.match_book(idx, title="Custom Folded Title", authors="Alice"), b1)
        self.assertIs(shelf_matcher.match_book(idx, title="No Norm", authors="Bob"), b2)

    def test_empty_title_without_isbn_returns_none(self):
        b1 = {"id": 1, "title": "Dune", "authors": "Frank Herbert", "isbn": ""}
        idx = shelf_matcher.build_shelf_index([b1])
        self.assertIsNone(shelf_matcher.match_book(idx, title="   ", authors="Frank Herbert"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
