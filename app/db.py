"""SQLite (WAL) + FTS5 external-content index."""
import os
import secrets
import sqlite3
from pathlib import Path

DATA_DIR = Path(os.getenv("BOOKPLATE_DATA_DIR") or Path(__file__).resolve().parent.parent / "data")
DB_PATH = DATA_DIR / "ebook.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY,
  username TEXT UNIQUE NOT NULL COLLATE NOCASE,
  email TEXT NOT NULL DEFAULT '',
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user',
  status TEXT NOT NULL DEFAULT 'active',
  token_version INTEGER NOT NULL DEFAULT 1,
  timezone TEXT NOT NULL DEFAULT 'UTC',
  koreader_auth_key TEXT NOT NULL DEFAULT '',
  broadcast_kindle_opt_out INTEGER NOT NULL DEFAULT 0,
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS oidc_identities(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  issuer TEXT NOT NULL,
  sub TEXT NOT NULL,
  email TEXT NOT NULL DEFAULT '',
  created_at TEXT DEFAULT (datetime('now')),
  UNIQUE(issuer, sub)
);
-- app-managed settings (DB value wins over env fallback; see app/settings.py)
CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL DEFAULT ''
);
-- books = unique content-addressed files
CREATE TABLE IF NOT EXISTS books(
  id INTEGER PRIMARY KEY,
  sha256 TEXT UNIQUE NOT NULL,
  ext TEXT NOT NULL,
  size INTEGER NOT NULL,
  title TEXT NOT NULL DEFAULT 'Unknown title',
  norm_title TEXT NOT NULL DEFAULT '',
  authors TEXT NOT NULL DEFAULT '',
  isbn TEXT NOT NULL DEFAULT '',
  language TEXT NOT NULL DEFAULT '',
  categories TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  year INTEGER,
  series TEXT,
  series_index REAL,
  zlib_id TEXT,
  cover_ext TEXT,
  cover_color TEXT,
  cover_mtime INTEGER,
  md5 TEXT,
  koreader_md5 TEXT,
  source TEXT NOT NULL DEFAULT 'upload',
  locked_fields TEXT NOT NULL DEFAULT '',
  work_group_id TEXT,
  added_by INTEGER REFERENCES users(id),
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS user_books(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
  added_at TEXT DEFAULT (datetime('now')),
  deleted_at TEXT,
  PRIMARY KEY (user_id, book_id)
);
CREATE TABLE IF NOT EXISTS download_jobs(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  zlib_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  authors TEXT NOT NULL DEFAULT '',
  cover_url TEXT NOT NULL DEFAULT '',
  ext TEXT NOT NULL DEFAULT '',
  size_text TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'queued',
  error TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0,
  bytes_done INTEGER,
  bytes_total INTEGER,
  next_attempt_at TEXT,
  source TEXT NOT NULL DEFAULT 'zlibrary',
  meta_json TEXT NOT NULL DEFAULT '',
  created_at TEXT DEFAULT (datetime('now')),
  updated_at TEXT DEFAULT (datetime('now')),
  UNIQUE(user_id, source, zlib_id)
);
CREATE TABLE IF NOT EXISTS kindle_devices(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  label TEXT NOT NULL DEFAULT '',
  email TEXT NOT NULL,
  is_default INTEGER NOT NULL DEFAULT 0,
  created_at TEXT DEFAULT (datetime('now')),
  UNIQUE(user_id, email)
);
CREATE TABLE IF NOT EXISTS shares(
  id INTEGER PRIMARY KEY,
  book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
  from_user INTEGER NOT NULL REFERENCES users(id),
  to_user INTEGER NOT NULL REFERENCES users(id),
  created_at TEXT DEFAULT (datetime('now')),
  UNIQUE(book_id, to_user)
);
CREATE TABLE IF NOT EXISTS collections(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL COLLATE NOCASE,
  created_at TEXT DEFAULT (datetime('now')),
  UNIQUE(user_id, name)
);
CREATE TABLE IF NOT EXISTS collection_books(
  collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
  book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
  added_at TEXT DEFAULT (datetime('now')),
  PRIMARY KEY (collection_id, book_id)
);
CREATE TABLE IF NOT EXISTS collection_shares(
  collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
  to_user INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  can_edit INTEGER NOT NULL DEFAULT 0,
  created_at TEXT DEFAULT (datetime('now')),
  PRIMARY KEY(collection_id, to_user)
);
CREATE TABLE IF NOT EXISTS public_links(
  id INTEGER PRIMARY KEY,
  token_hash TEXT UNIQUE NOT NULL,
  token_prefix TEXT NOT NULL DEFAULT '',
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  target_type TEXT NOT NULL CHECK(target_type IN ('book','collection')),
  target_id INTEGER NOT NULL,
  label TEXT NOT NULL DEFAULT '',
  password_hash TEXT NOT NULL DEFAULT '',
  max_downloads INTEGER,
  download_count INTEGER NOT NULL DEFAULT 0,
  expires_at TEXT,
  revoked_at TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);
-- highlights, underlines, bookmarks (per user; book_id nullable for external imports)
CREATE TABLE IF NOT EXISTS annotations(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  book_id INTEGER REFERENCES books(id) ON DELETE SET NULL,
  cfi TEXT NOT NULL,
  text TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  color TEXT NOT NULL DEFAULT 'yellow',
  kind TEXT NOT NULL DEFAULT 'highlight',
  shared INTEGER NOT NULL DEFAULT 0,
  tags TEXT NOT NULL DEFAULT '',
  source_title TEXT NOT NULL DEFAULT '',
  source_authors TEXT NOT NULL DEFAULT '',
  source_kind TEXT NOT NULL DEFAULT 'bookplate',
  source_location TEXT NOT NULL DEFAULT '',
  dedup_hash TEXT,
  favorited INTEGER NOT NULL DEFAULT 0,
  review_state TEXT NOT NULL DEFAULT 'active',
  review_count INTEGER NOT NULL DEFAULT 0,
  review_interval_days REAL NOT NULL DEFAULT 1,
  next_review_at TEXT,
  last_reviewed_at TEXT,
  client_id TEXT,
  updated_at TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS vocab_items(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  book_id INTEGER REFERENCES books(id) ON DELETE SET NULL,
  cfi TEXT NOT NULL DEFAULT '',
  word TEXT NOT NULL,
  norm_word TEXT NOT NULL,
  definition TEXT NOT NULL DEFAULT '',
  translation TEXT NOT NULL DEFAULT '',
  target_lang TEXT NOT NULL DEFAULT '',
  context_sentence TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '',
  tags TEXT NOT NULL DEFAULT '',
  source_title TEXT NOT NULL DEFAULT '',
  source_authors TEXT NOT NULL DEFAULT '',
  source_kind TEXT NOT NULL DEFAULT 'bookplate',
  ease_factor REAL NOT NULL DEFAULT 2.5,
  interval_days REAL NOT NULL DEFAULT 0,
  repetitions INTEGER NOT NULL DEFAULT 0,
  lapses INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'new',
  next_review_at TEXT,
  last_reviewed_at TEXT,
  created_at TEXT DEFAULT (datetime('now')),
  updated_at TEXT DEFAULT (datetime('now')),
  UNIQUE(user_id, norm_word)
);
CREATE TABLE IF NOT EXISTS review_settings(
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  daily_highlights INTEGER NOT NULL DEFAULT 5,
  daily_vocab INTEGER NOT NULL DEFAULT 10,
  include_external INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS review_logs(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  item_type TEXT NOT NULL CHECK(item_type IN ('highlight','vocab')),
  item_id INTEGER NOT NULL,
  action TEXT NOT NULL,
  prev_state_json TEXT NOT NULL DEFAULT '',
  reviewed_at TEXT DEFAULT (datetime('now'))
);
-- per-user shelf metadata: read status + rating + journal (nothing = unset)
CREATE TABLE IF NOT EXISTS user_book_meta(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
  status TEXT CHECK(status IN ('want','reading','read','dnf')),
  rating REAL CHECK(rating BETWEEN 0 AND 5),
  started_at TEXT,
  finished_at TEXT,
  review TEXT NOT NULL DEFAULT '',
  tags TEXT NOT NULL DEFAULT '',
  reread_count INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT DEFAULT (datetime('now')),
  PRIMARY KEY (user_id, book_id)
);
CREATE TABLE IF NOT EXISTS reading_log(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
  started_at TEXT,
  finished_at TEXT,
  rating REAL CHECK(rating BETWEEN 0 AND 5),
  notes TEXT NOT NULL DEFAULT '',
  hardcover_synced_at TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS wishlist(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  authors TEXT NOT NULL DEFAULT '',
  isbn TEXT NOT NULL DEFAULT '',
  series TEXT NOT NULL DEFAULT '',
  series_index REAL,
  cover_url TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'manual',
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS user_integrations(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  provider TEXT NOT NULL,
  token TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  last_sync_at TEXT,
  last_error TEXT NOT NULL DEFAULT '',
  last_error_at TEXT,
  PRIMARY KEY(user_id, provider)
);
CREATE TABLE IF NOT EXISTS smart_shelves(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL COLLATE NOCASE,
  rules_json TEXT NOT NULL DEFAULT '{}',
  sort_by TEXT NOT NULL DEFAULT 'recent',
  created_at TEXT DEFAULT (datetime('now')),
  updated_at TEXT DEFAULT (datetime('now')),
  UNIQUE(user_id, name)
);
-- estimated reading time: one row per day-of-reading increment (see put_progress)
CREATE TABLE IF NOT EXISTS reading_sessions(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
  ts TEXT DEFAULT (datetime('now')),
  pct_from INTEGER,
  pct_to INTEGER,
  minutes REAL
);
-- per-user reading position (epub CFI + percent); server-synced from the reader
CREATE TABLE IF NOT EXISTS reading_progress(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
  cfi TEXT NOT NULL DEFAULT '',
  pct INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT DEFAULT (datetime('now')),
  PRIMARY KEY (user_id, book_id)
);
-- per-user API tokens for external tools / MCP clients (hash-only at rest)
CREATE TABLE IF NOT EXISTS api_tokens(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash TEXT UNIQUE NOT NULL,
  token_prefix TEXT NOT NULL DEFAULT '',
  label TEXT NOT NULL DEFAULT '',
  last_used_at TEXT,
  expires_at TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);
-- pool of Z-Library accounts (each gets its own CLI session dir); the pool is
-- server-wide, jobs are NOT bound to an account — the worker rotates through
-- whatever account still has daily quota at claim time
CREATE TABLE IF NOT EXISTS zlib_accounts(
  id INTEGER PRIMARY KEY,
  label TEXT NOT NULL DEFAULT '',
  email TEXT UNIQUE NOT NULL,
  password TEXT NOT NULL DEFAULT '',
  domain TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  ord INTEGER NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  created_at TEXT DEFAULT (datetime('now')),
  updated_at TEXT DEFAULT (datetime('now'))
);
-- per-account capacity ledger: quota snapshots, resets, exhaustions, downloads
-- (account_id=0 rows are pool-wide events, e.g. 'all accounts exhausted')
CREATE TABLE IF NOT EXISTS zlib_usage(
  id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL DEFAULT 0,
  ts TEXT DEFAULT (datetime('now')),
  event TEXT NOT NULL,
  daily_amount INTEGER,
  daily_allowed INTEGER,
  daily_remaining INTEGER,
  detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY,
  ts TEXT DEFAULT (datetime('now')),
  actor_id INTEGER,
  actor_name TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS koreader_progress(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  document TEXT NOT NULL,
  progress TEXT NOT NULL DEFAULT '',
  percentage REAL NOT NULL DEFAULT 0,
  device TEXT NOT NULL DEFAULT '',
  device_id TEXT NOT NULL DEFAULT '',
  updated_at TEXT DEFAULT (datetime('now')),
  PRIMARY KEY (user_id, document)
);
CREATE TABLE IF NOT EXISTS reading_goals(
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  yearly_books INTEGER NOT NULL DEFAULT 0,
  daily_minutes INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS email_broadcasts(
  id INTEGER PRIMARY KEY,
  book_id INTEGER REFERENCES books(id) ON DELETE SET NULL,
  book_title TEXT NOT NULL DEFAULT '',
  book_ext TEXT NOT NULL DEFAULT '',
  actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  actor_name TEXT NOT NULL DEFAULT '',
  target TEXT NOT NULL DEFAULT 'email',
  subject TEXT NOT NULL DEFAULT '',
  message TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'queued',
  total_count INTEGER NOT NULL DEFAULT 0,
  sent_count INTEGER NOT NULL DEFAULT 0,
  failed_count INTEGER NOT NULL DEFAULT 0,
  skipped_users INTEGER NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  created_at TEXT DEFAULT (datetime('now')),
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS email_broadcast_recipients(
  id INTEGER PRIMARY KEY,
  broadcast_id INTEGER NOT NULL REFERENCES email_broadcasts(id) ON DELETE CASCADE,
  user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  username TEXT NOT NULL DEFAULT '',
  email TEXT NOT NULL,
  channel TEXT NOT NULL DEFAULT 'email',
  status TEXT NOT NULL DEFAULT 'pending',
  error TEXT NOT NULL DEFAULT '',
  sent_at TEXT
);
CREATE TABLE IF NOT EXISTS kobo_tokens(
  id INTEGER PRIMARY KEY,
  user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash TEXT UNIQUE NOT NULL,
  token_prefix TEXT NOT NULL DEFAULT '',
  shelf_type TEXT NOT NULL DEFAULT 'all',
  shelf_id INTEGER,
  kepub_enabled INTEGER NOT NULL DEFAULT 1,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT DEFAULT (datetime('now')),
  last_sync_at TEXT
);
CREATE TABLE IF NOT EXISTS kobo_synced_books(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
  synced_at TEXT DEFAULT (datetime('now')),
  archived INTEGER NOT NULL DEFAULT 0,
  meta_hash TEXT NOT NULL DEFAULT '',
  spent_minutes REAL NOT NULL DEFAULT 0,
  PRIMARY KEY(user_id, book_id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS books_fts USING fts5(
  title, authors, categories, isbn, series, description, language, year, ext,
  content='books', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS books_fts_ai AFTER INSERT ON books BEGIN
  INSERT INTO books_fts(rowid, title, authors, categories, isbn, series, description, language, year, ext)
  VALUES (new.id, new.title, new.authors, new.categories, new.isbn, COALESCE(new.series, ''), new.description,
          COALESCE(new.language, ''), COALESCE(CAST(new.year AS TEXT), ''), COALESCE(new.ext, ''));
END;
CREATE TRIGGER IF NOT EXISTS books_fts_ad AFTER DELETE ON books BEGIN
  INSERT INTO books_fts(books_fts, rowid, title, authors, categories, isbn, series, description, language, year, ext)
  VALUES('delete', old.id, old.title, old.authors, old.categories, old.isbn, COALESCE(old.series, ''), old.description,
         COALESCE(old.language, ''), COALESCE(CAST(old.year AS TEXT), ''), COALESCE(old.ext, ''));
END;
CREATE TRIGGER IF NOT EXISTS books_fts_au AFTER UPDATE ON books BEGIN
  INSERT INTO books_fts(books_fts, rowid, title, authors, categories, isbn, series, description, language, year, ext)
  VALUES('delete', old.id, old.title, old.authors, old.categories, old.isbn, COALESCE(old.series, ''), old.description,
         COALESCE(old.language, ''), COALESCE(CAST(old.year AS TEXT), ''), COALESCE(old.ext, ''));
  INSERT INTO books_fts(rowid, title, authors, categories, isbn, series, description, language, year, ext)
  VALUES (new.id, new.title, new.authors, new.categories, new.isbn, COALESCE(new.series, ''), new.description,
          COALESCE(new.language, ''), COALESCE(CAST(new.year AS TEXT), ''), COALESCE(new.ext, ''));
END;
CREATE VIRTUAL TABLE IF NOT EXISTS user_book_meta_fts USING fts5(
  user_id UNINDEXED, book_id UNINDEXED, tags, review
);
CREATE TRIGGER IF NOT EXISTS user_book_meta_fts_ai AFTER INSERT ON user_book_meta BEGIN
  DELETE FROM user_book_meta_fts WHERE user_id=new.user_id AND book_id=new.book_id;
  INSERT INTO user_book_meta_fts(user_id, book_id, tags, review)
  VALUES (new.user_id, new.book_id, COALESCE(new.tags, ''), COALESCE(new.review, ''));
END;
CREATE TRIGGER IF NOT EXISTS user_book_meta_fts_ad AFTER DELETE ON user_book_meta BEGIN
  DELETE FROM user_book_meta_fts WHERE user_id=old.user_id AND book_id=old.book_id;
END;
CREATE TRIGGER IF NOT EXISTS user_book_meta_fts_au AFTER UPDATE OF tags, review ON user_book_meta BEGIN
  DELETE FROM user_book_meta_fts WHERE user_id=old.user_id AND book_id=old.book_id;
  INSERT INTO user_book_meta_fts(user_id, book_id, tags, review)
  VALUES (new.user_id, new.book_id, COALESCE(new.tags, ''), COALESCE(new.review, ''));
END;
CREATE VIRTUAL TABLE IF NOT EXISTS annotations_fts USING fts5(
  text, note, tags, source_title, source_authors, content='annotations', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS annotations_fts_ai AFTER INSERT ON annotations BEGIN
  INSERT INTO annotations_fts(rowid, text, note, tags, source_title, source_authors)
  VALUES (new.id, new.text, new.note, new.tags, new.source_title, new.source_authors);
END;
CREATE TRIGGER IF NOT EXISTS annotations_fts_ad AFTER DELETE ON annotations BEGIN
  INSERT INTO annotations_fts(annotations_fts, rowid, text, note, tags, source_title, source_authors)
  VALUES('delete', old.id, old.text, old.note, old.tags, old.source_title, old.source_authors);
END;
CREATE TRIGGER IF NOT EXISTS annotations_fts_au AFTER UPDATE ON annotations BEGIN
  INSERT INTO annotations_fts(annotations_fts, rowid, text, note, tags, source_title, source_authors)
  VALUES('delete', old.id, old.text, old.note, old.tags, old.source_title, old.source_authors);
  INSERT INTO annotations_fts(rowid, text, note, tags, source_title, source_authors)
  VALUES (new.id, new.text, new.note, new.tags, new.source_title, new.source_authors);
END;
CREATE VIRTUAL TABLE IF NOT EXISTS vocab_fts USING fts5(
  word, definition, translation, context_sentence, notes, tags, source_title,
  content='vocab_items', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS vocab_fts_ai AFTER INSERT ON vocab_items BEGIN
  INSERT INTO vocab_fts(rowid, word, definition, translation, context_sentence, notes, tags, source_title)
  VALUES (new.id, new.word, new.definition, new.translation, new.context_sentence, new.notes, new.tags, new.source_title);
END;
CREATE TRIGGER IF NOT EXISTS vocab_fts_ad AFTER DELETE ON vocab_items BEGIN
  INSERT INTO vocab_fts(vocab_fts, rowid, word, definition, translation, context_sentence, notes, tags, source_title)
  VALUES('delete', old.id, old.word, old.definition, old.translation, old.context_sentence, old.notes, old.tags, old.source_title);
END;
CREATE TRIGGER IF NOT EXISTS vocab_fts_au AFTER UPDATE ON vocab_items BEGIN
  INSERT INTO vocab_fts(vocab_fts, rowid, word, definition, translation, context_sentence, notes, tags, source_title)
  VALUES('delete', old.id, old.word, old.definition, old.translation, old.context_sentence, old.notes, old.tags, old.source_title);
  INSERT INTO vocab_fts(rowid, word, definition, translation, context_sentence, notes, tags, source_title)
  VALUES (new.id, new.word, new.definition, new.translation, new.context_sentence, new.notes, new.tags, new.source_title);
END;
"""

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_books_created ON books(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_books_norm_title ON books(norm_title);
CREATE INDEX IF NOT EXISTS idx_books_series ON books(series COLLATE NOCASE, series_index);
CREATE INDEX IF NOT EXISTS idx_books_zlib_id ON books(zlib_id);
CREATE INDEX IF NOT EXISTS idx_user_books_book ON user_books(book_id);
CREATE INDEX IF NOT EXISTS idx_shares_to_user ON shares(to_user, book_id);
CREATE INDEX IF NOT EXISTS idx_shares_book ON shares(book_id);
CREATE INDEX IF NOT EXISTS idx_collection_books_book ON collection_books(book_id);
CREATE INDEX IF NOT EXISTS idx_annotations_user_book ON annotations(user_id, book_id, id);
CREATE INDEX IF NOT EXISTS idx_annotations_book_user ON annotations(book_id, user_id);
CREATE INDEX IF NOT EXISTS idx_annotations_user_review ON annotations(user_id, review_state, next_review_at);
CREATE INDEX IF NOT EXISTS idx_annotations_user_dedup ON annotations(user_id, dedup_hash);
CREATE UNIQUE INDEX IF NOT EXISTS idx_annotations_user_client_id ON annotations(user_id, client_id) WHERE client_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_vocab_user_review ON vocab_items(user_id, state, next_review_at);
CREATE INDEX IF NOT EXISTS idx_vocab_user_book ON vocab_items(user_id, book_id);
CREATE INDEX IF NOT EXISTS idx_review_logs_user_ts ON review_logs(user_id, reviewed_at);
CREATE INDEX IF NOT EXISTS idx_reading_sessions_user_ts ON reading_sessions(user_id, ts);
CREATE INDEX IF NOT EXISTS idx_reading_progress_user_updated ON reading_progress(user_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_download_jobs_status_next ON download_jobs(status, next_attempt_at, updated_at);
CREATE INDEX IF NOT EXISTS idx_audit_log_ts ON audit_log(ts DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_books_md5 ON books(md5);
CREATE INDEX IF NOT EXISTS idx_books_koreader_md5 ON books(koreader_md5);
CREATE INDEX IF NOT EXISTS idx_user_books_deleted ON user_books(user_id, deleted_at);
CREATE INDEX IF NOT EXISTS idx_email_broadcasts_created ON email_broadcasts(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_email_broadcast_recipients_bid ON email_broadcast_recipients(broadcast_id, id);
CREATE INDEX IF NOT EXISTS idx_smart_shelves_user ON smart_shelves(user_id);
CREATE INDEX IF NOT EXISTS idx_kobo_tokens_hash ON kobo_tokens(token_hash);
CREATE INDEX IF NOT EXISTS idx_books_work_group ON books(work_group_id);
CREATE INDEX IF NOT EXISTS idx_reading_log_user_book ON reading_log(user_id, book_id, id);
CREATE INDEX IF NOT EXISTS idx_wishlist_user ON wishlist(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_public_links_hash ON public_links(token_hash);
CREATE INDEX IF NOT EXISTS idx_public_links_user ON public_links(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_collection_shares_user ON collection_shares(to_user, collection_id);
"""


class _Conn(sqlite3.Connection):
    """with-block commits/rolls back AND closes. Without close(), connections
    linger as open db+wal fd pairs — sqlite3 defers cross-thread dealloc, so
    the threadpool's refcount-frees never released them deterministically."""

    def __exit__(self, et, ev, tb):
        try:
            if et is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


def conn() -> sqlite3.Connection:
    DATA_DIR.mkdir(exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=10, factory=_Conn)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA busy_timeout=10000")
    return c


def init() -> None:
    with conn() as c:
        c.execute("PRAGMA journal_mode=WAL")
        existing_tables = {
            r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        had_anno_fts = "annotations_fts" in existing_tables
        had_vocab_fts = "vocab_fts" in existing_tables
        had_ubm_fts = "user_book_meta_fts" in existing_tables
        c.executescript(SCHEMA)
        # pre-existing DBs: CREATE TABLE IF NOT EXISTS won't add new columns
        cols = {r["name"] for r in c.execute("PRAGMA table_info(download_jobs)")}
        if "source" not in cols:
            c.execute("ALTER TABLE download_jobs ADD COLUMN source TEXT NOT NULL DEFAULT 'zlibrary'")
        if "meta_json" not in cols:
            c.execute("ALTER TABLE download_jobs ADD COLUMN meta_json TEXT NOT NULL DEFAULT ''")
        if cols:
            dq_unique_sets = []
            for idx in c.execute("PRAGMA index_list(download_jobs)").fetchall():
                if idx["unique"]:
                    icols = [
                        ir["name"]
                        for ir in c.execute(f"PRAGMA index_info('{idx['name']}')").fetchall()
                    ]
                    dq_unique_sets.append(tuple(icols))
            if ("user_id", "source", "zlib_id") not in dq_unique_sets:
                c.commit()
                c.execute("PRAGMA foreign_keys=OFF")
                try:
                    c.execute("BEGIN")
                    c.execute("""CREATE TABLE download_jobs_new(
                      id INTEGER PRIMARY KEY,
                      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                      zlib_id TEXT NOT NULL,
                      title TEXT NOT NULL DEFAULT '',
                      authors TEXT NOT NULL DEFAULT '',
                      cover_url TEXT NOT NULL DEFAULT '',
                      ext TEXT NOT NULL DEFAULT '',
                      size_text TEXT NOT NULL DEFAULT '',
                      status TEXT NOT NULL DEFAULT 'queued',
                      error TEXT NOT NULL DEFAULT '',
                      attempts INTEGER NOT NULL DEFAULT 0,
                      bytes_done INTEGER,
                      bytes_total INTEGER,
                      next_attempt_at TEXT,
                      source TEXT NOT NULL DEFAULT 'zlibrary',
                      meta_json TEXT NOT NULL DEFAULT '',
                      created_at TEXT DEFAULT (datetime('now')),
                      updated_at TEXT DEFAULT (datetime('now')),
                      UNIQUE(user_id, source, zlib_id)
                    )""")
                    src_expr = "source" if "source" in cols else "'zlibrary'"
                    meta_expr = "meta_json" if "meta_json" in cols else "''"
                    def _dq_col(name: str, default: str) -> str:
                        return name if name in cols else default

                    c.execute(f"""INSERT OR IGNORE INTO download_jobs_new(
                        id, user_id, zlib_id, title, authors, cover_url, ext, size_text,
                        status, error, attempts, bytes_done, bytes_total, next_attempt_at,
                        source, meta_json, created_at, updated_at
                      )
                      SELECT id, user_id, zlib_id,
                             {_dq_col('title', "''")}, {_dq_col('authors', "''")},
                             {_dq_col('cover_url', "''")}, {_dq_col('ext', "''")},
                             {_dq_col('size_text', "''")}, {_dq_col('status', "'queued'")},
                             {_dq_col('error', "''")}, {_dq_col('attempts', '0')},
                             {_dq_col('bytes_done', 'NULL')}, {_dq_col('bytes_total', 'NULL')},
                             {_dq_col('next_attempt_at', 'NULL')}, {src_expr}, {meta_expr},
                             {_dq_col('created_at', "datetime('now')")},
                             {_dq_col('updated_at', "datetime('now')")}
                      FROM download_jobs""")
                    c.execute("DROP TABLE download_jobs")
                    c.execute("ALTER TABLE download_jobs_new RENAME TO download_jobs")
                    c.commit()
                except Exception:
                    c.rollback()
                    raise
                finally:
                    c.execute("PRAGMA foreign_keys=ON")
        ucols = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
        if "email" in ucols and "username" not in ucols:
            c.execute("ALTER TABLE users RENAME COLUMN email TO username")
            ucols = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
        if "email" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN email TEXT NOT NULL DEFAULT ''")
        if "role" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
        if "status" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
        if "token_version" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1")
        if "timezone" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN timezone TEXT NOT NULL DEFAULT 'UTC'")
        if "koreader_auth_key" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN koreader_auth_key TEXT NOT NULL DEFAULT ''")
        if "broadcast_kindle_opt_out" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN broadcast_kindle_opt_out INTEGER NOT NULL DEFAULT 0")
        at_cols = {r["name"] for r in c.execute("PRAGMA table_info(api_tokens)")}
        if at_cols:
            if "token_prefix" not in at_cols:
                c.execute("ALTER TABLE api_tokens ADD COLUMN token_prefix TEXT NOT NULL DEFAULT ''")
            if "last_used_at" not in at_cols:
                c.execute("ALTER TABLE api_tokens ADD COLUMN last_used_at TEXT")
            if "expires_at" not in at_cols:
                c.execute("ALTER TABLE api_tokens ADD COLUMN expires_at TEXT")
        kd_cols = {r["name"] for r in c.execute("PRAGMA table_info(kindle_devices)")}
        if kd_cols and "is_default" not in kd_cols:
            c.execute("ALTER TABLE kindle_devices ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0")
            c.execute(
                """UPDATE kindle_devices SET is_default=1
                   WHERE id IN (SELECT MIN(id) FROM kindle_devices GROUP BY user_id)"""
            )
        ksb_cols = {r["name"] for r in c.execute("PRAGMA table_info(kobo_synced_books)")}
        if ksb_cols:
            if "meta_hash" not in ksb_cols:
                c.execute("ALTER TABLE kobo_synced_books ADD COLUMN meta_hash TEXT NOT NULL DEFAULT ''")
            if "spent_minutes" not in ksb_cols:
                c.execute("ALTER TABLE kobo_synced_books ADD COLUMN spent_minutes REAL NOT NULL DEFAULT 0")
        rl_cols = {r["name"] for r in c.execute("PRAGMA table_info(review_logs)")}
        if rl_cols and "prev_state_json" not in rl_cols:
            c.execute("ALTER TABLE review_logs ADD COLUMN prev_state_json TEXT NOT NULL DEFAULT ''")
        bcols = {r["name"] for r in c.execute("PRAGMA table_info(books)")}
        if "cover_color" not in bcols:
            c.execute("ALTER TABLE books ADD COLUMN cover_color TEXT")
        if "series" not in bcols:
            c.execute("ALTER TABLE books ADD COLUMN series TEXT")
        if "series_index" not in bcols:
            c.execute("ALTER TABLE books ADD COLUMN series_index REAL")
        # store origin id (z-lib book id / libgen md5) — links shelf books back to
        # store search results so the UI can show "On shelf ✓"
        if "zlib_id" not in bcols:
            c.execute("ALTER TABLE books ADD COLUMN zlib_id TEXT")
        if "cover_mtime" not in bcols:
            c.execute("ALTER TABLE books ADD COLUMN cover_mtime INTEGER")
        if "md5" not in bcols:
            c.execute("ALTER TABLE books ADD COLUMN md5 TEXT")
        if "koreader_md5" not in bcols:
            c.execute("ALTER TABLE books ADD COLUMN koreader_md5 TEXT")
        if "locked_fields" not in bcols:
            c.execute("ALTER TABLE books ADD COLUMN locked_fields TEXT NOT NULL DEFAULT ''")
        if "work_group_id" not in bcols:
            c.execute("ALTER TABLE books ADD COLUMN work_group_id TEXT")
        ubcols = {r["name"] for r in c.execute("PRAGMA table_info(user_books)")}
        if ubcols and "deleted_at" not in ubcols:
            c.execute("ALTER TABLE user_books ADD COLUMN deleted_at TEXT")
        ainfo = list(c.execute("PRAGMA table_info(annotations)"))
        acols = {r["name"] for r in ainfo}
        if acols and "shared" not in acols:
            c.execute("ALTER TABLE annotations ADD COLUMN shared INTEGER NOT NULL DEFAULT 0")
            acols.add("shared")
        book_id_col = next((r for r in ainfo if r["name"] == "book_id"), None)
        afks = list(c.execute("PRAGMA foreign_key_list(annotations)")) if acols else []
        has_cascade_book_fk = any(
            fk["table"] == "books" and fk["from"] == "book_id" and (fk["on_delete"] or "").upper() == "CASCADE"
            for fk in afks
        )
        needs_anno_rebuild = bool((book_id_col and book_id_col["notnull"] == 1) or has_cascade_book_fk)
        new_anno_cols = {
            "tags": "TEXT NOT NULL DEFAULT ''",
            "source_title": "TEXT NOT NULL DEFAULT ''",
            "source_authors": "TEXT NOT NULL DEFAULT ''",
            "source_kind": "TEXT NOT NULL DEFAULT 'bookplate'",
            "source_location": "TEXT NOT NULL DEFAULT ''",
            "dedup_hash": "TEXT",
            "favorited": "INTEGER NOT NULL DEFAULT 0",
            "review_state": "TEXT NOT NULL DEFAULT 'active'",
            "review_count": "INTEGER NOT NULL DEFAULT 0",
            "review_interval_days": "REAL NOT NULL DEFAULT 1",
            "next_review_at": "TEXT",
            "last_reviewed_at": "TEXT",
        }
        rebuild_anno_fts = False
        if needs_anno_rebuild:
            c.commit()
            c.execute("PRAGMA foreign_keys=OFF")
            try:
                c.execute("BEGIN")
                c.execute("DROP TRIGGER IF EXISTS annotations_fts_ai")
                c.execute("DROP TRIGGER IF EXISTS annotations_fts_ad")
                c.execute("DROP TRIGGER IF EXISTS annotations_fts_au")
                c.execute("DROP TABLE IF EXISTS annotations_fts")
                c.execute("""CREATE TABLE annotations_new(
                  id INTEGER PRIMARY KEY,
                  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                  book_id INTEGER REFERENCES books(id) ON DELETE SET NULL,
                  cfi TEXT NOT NULL,
                  text TEXT NOT NULL DEFAULT '',
                  note TEXT NOT NULL DEFAULT '',
                  color TEXT NOT NULL DEFAULT 'yellow',
                  kind TEXT NOT NULL DEFAULT 'highlight',
                  shared INTEGER NOT NULL DEFAULT 0,
                  tags TEXT NOT NULL DEFAULT '',
                  source_title TEXT NOT NULL DEFAULT '',
                  source_authors TEXT NOT NULL DEFAULT '',
                  source_kind TEXT NOT NULL DEFAULT 'bookplate',
                  source_location TEXT NOT NULL DEFAULT '',
                  dedup_hash TEXT,
                  favorited INTEGER NOT NULL DEFAULT 0,
                  review_state TEXT NOT NULL DEFAULT 'active',
                  review_count INTEGER NOT NULL DEFAULT 0,
                  review_interval_days REAL NOT NULL DEFAULT 1,
                  next_review_at TEXT,
                  last_reviewed_at TEXT,
                  client_id TEXT,
                  updated_at TEXT,
                  created_at TEXT DEFAULT (datetime('now'))
                )""")
                all_anno_cols = (
                    "id", "user_id", "book_id", "cfi", "text", "note", "color", "kind", "shared",
                    "tags", "source_title", "source_authors", "source_kind", "source_location",
                    "dedup_hash", "favorited", "review_state", "review_count", "review_interval_days",
                    "next_review_at", "last_reviewed_at", "client_id", "updated_at", "created_at",
                )
                copy_cols = [col for col in all_anno_cols if col in acols]
                cols_sql = ", ".join(copy_cols)
                c.execute(f"INSERT INTO annotations_new({cols_sql}) SELECT {cols_sql} FROM annotations")
                c.execute("DROP TABLE annotations")
                c.execute("ALTER TABLE annotations_new RENAME TO annotations")
                c.commit()
                rebuild_anno_fts = True
                acols = set(all_anno_cols)
            except Exception:
                c.rollback()
                raise
            finally:
                c.execute("PRAGMA foreign_keys=ON")
        elif acols:
            for col_name, col_def in new_anno_cols.items():
                if col_name not in acols:
                    c.execute(f"ALTER TABLE annotations ADD COLUMN {col_name} {col_def}")
                    rebuild_anno_fts = True
        if acols:
            for col_name, col_def in (("client_id", "TEXT"), ("updated_at", "TEXT")):
                if col_name not in acols:
                    c.execute(f"ALTER TABLE annotations ADD COLUMN {col_name} {col_def}")
                    acols.add(col_name)
        ubm_cols = {r["name"] for r in c.execute("PRAGMA table_info(user_book_meta)")}
        if ubm_cols:
            if "started_at" not in ubm_cols:
                c.execute("ALTER TABLE user_book_meta ADD COLUMN started_at TEXT")
            if "finished_at" not in ubm_cols:
                c.execute("ALTER TABLE user_book_meta ADD COLUMN finished_at TEXT")
            if "review" not in ubm_cols:
                c.execute("ALTER TABLE user_book_meta ADD COLUMN review TEXT NOT NULL DEFAULT ''")
            if "tags" not in ubm_cols:
                c.execute("ALTER TABLE user_book_meta ADD COLUMN tags TEXT NOT NULL DEFAULT ''")
            if "reread_count" not in ubm_cols:
                c.execute("ALTER TABLE user_book_meta ADD COLUMN reread_count INTEGER NOT NULL DEFAULT 0")
        ui_cols = {r["name"] for r in c.execute("PRAGMA table_info(user_integrations)")}
        if ui_cols:
            if "last_error" not in ui_cols:
                c.execute("ALTER TABLE user_integrations ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
            if "last_error_at" not in ui_cols:
                c.execute("ALTER TABLE user_integrations ADD COLUMN last_error_at TEXT")
        rl_cols = {r["name"] for r in c.execute("PRAGMA table_info(reading_log)")}
        if rl_cols and "hardcover_synced_at" not in rl_cols:
            c.execute("ALTER TABLE reading_log ADD COLUMN hardcover_synced_at TEXT")
        fts_cols = {r["name"] for r in c.execute("PRAGMA table_info(books_fts)")}
        if not {"series", "description", "language", "year", "ext"}.issubset(fts_cols):
            for stmt in (
                "DROP TRIGGER IF EXISTS books_fts_ai",
                "DROP TRIGGER IF EXISTS books_fts_ad",
                "DROP TRIGGER IF EXISTS books_fts_au",
                "DROP TABLE IF EXISTS books_fts",
                """CREATE VIRTUAL TABLE books_fts USING fts5(
                   title, authors, categories, isbn, series, description, language, year, ext,
                   content='books', content_rowid='id')""",
                """CREATE TRIGGER books_fts_ai AFTER INSERT ON books BEGIN
                   INSERT INTO books_fts(rowid, title, authors, categories, isbn, series, description, language, year, ext)
                   VALUES (new.id, new.title, new.authors, new.categories, new.isbn,
                           COALESCE(new.series, ''), new.description,
                           COALESCE(new.language, ''), COALESCE(CAST(new.year AS TEXT), ''), COALESCE(new.ext, '')); END""",
                """CREATE TRIGGER books_fts_ad AFTER DELETE ON books BEGIN
                   INSERT INTO books_fts(books_fts, rowid, title, authors, categories, isbn, series, description, language, year, ext)
                   VALUES('delete', old.id, old.title, old.authors, old.categories, old.isbn,
                           COALESCE(old.series, ''), old.description,
                           COALESCE(old.language, ''), COALESCE(CAST(old.year AS TEXT), ''), COALESCE(old.ext, '')); END""",
                """CREATE TRIGGER books_fts_au AFTER UPDATE ON books BEGIN
                   INSERT INTO books_fts(books_fts, rowid, title, authors, categories, isbn, series, description, language, year, ext)
                   VALUES('delete', old.id, old.title, old.authors, old.categories, old.isbn,
                           COALESCE(old.series, ''), old.description,
                           COALESCE(old.language, ''), COALESCE(CAST(old.year AS TEXT), ''), COALESCE(old.ext, ''));
                   INSERT INTO books_fts(rowid, title, authors, categories, isbn, series, description, language, year, ext)
                   VALUES (new.id, new.title, new.authors, new.categories, new.isbn,
                           COALESCE(new.series, ''), new.description,
                           COALESCE(new.language, ''), COALESCE(CAST(new.year AS TEXT), ''), COALESCE(new.ext, '')); END""",
                "INSERT INTO books_fts(books_fts) VALUES('rebuild')",
            ):
                c.execute(stmt)
        # Ensure user_book_meta_fts exists and stays synced for per-user tag/review search
        umfts_cols = {r["name"] for r in c.execute("PRAGMA table_info(user_book_meta_fts)")}
        expected_umfts = {"user_id", "book_id", "tags", "review"}
        if not expected_umfts.issubset(umfts_cols) or not had_ubm_fts:
            for stmt in (
                "DROP TRIGGER IF EXISTS user_book_meta_fts_ai",
                "DROP TRIGGER IF EXISTS user_book_meta_fts_ad",
                "DROP TRIGGER IF EXISTS user_book_meta_fts_au",
                "DROP TABLE IF EXISTS user_book_meta_fts",
                """CREATE VIRTUAL TABLE user_book_meta_fts USING fts5(
                   user_id UNINDEXED, book_id UNINDEXED, tags, review)""",
                """CREATE TRIGGER user_book_meta_fts_ai AFTER INSERT ON user_book_meta BEGIN
                   DELETE FROM user_book_meta_fts WHERE user_id=new.user_id AND book_id=new.book_id;
                   INSERT INTO user_book_meta_fts(user_id, book_id, tags, review)
                   VALUES (new.user_id, new.book_id, COALESCE(new.tags, ''), COALESCE(new.review, '')); END""",
                """CREATE TRIGGER user_book_meta_fts_ad AFTER DELETE ON user_book_meta BEGIN
                   DELETE FROM user_book_meta_fts WHERE user_id=old.user_id AND book_id=old.book_id; END""",
                """CREATE TRIGGER user_book_meta_fts_au AFTER UPDATE OF tags, review ON user_book_meta BEGIN
                   DELETE FROM user_book_meta_fts WHERE user_id=old.user_id AND book_id=old.book_id;
                   INSERT INTO user_book_meta_fts(user_id, book_id, tags, review)
                   VALUES (new.user_id, new.book_id, COALESCE(new.tags, ''), COALESCE(new.review, '')); END""",
                """INSERT INTO user_book_meta_fts(user_id, book_id, tags, review)
                   SELECT user_id, book_id, COALESCE(tags, ''), COALESCE(review, '')
                   FROM user_book_meta
                   WHERE COALESCE(tags, '') != '' OR COALESCE(review, '') != ''""",
            ):
                c.execute(stmt)
        # Ensure annotations_fts exists and stays synced after legacy rebuild/alter
        afts_cols = {r["name"] for r in c.execute("PRAGMA table_info(annotations_fts)")}
        expected_afts = {"text", "note", "tags", "source_title", "source_authors"}
        if not expected_afts.issubset(afts_cols) or rebuild_anno_fts or not had_anno_fts:
            for stmt in (
                "DROP TRIGGER IF EXISTS annotations_fts_ai",
                "DROP TRIGGER IF EXISTS annotations_fts_ad",
                "DROP TRIGGER IF EXISTS annotations_fts_au",
                "DROP TABLE IF EXISTS annotations_fts",
                """CREATE VIRTUAL TABLE annotations_fts USING fts5(
                   text, note, tags, source_title, source_authors,
                   content='annotations', content_rowid='id')""",
                """CREATE TRIGGER annotations_fts_ai AFTER INSERT ON annotations BEGIN
                   INSERT INTO annotations_fts(rowid, text, note, tags, source_title, source_authors)
                   VALUES (new.id, new.text, new.note, new.tags, new.source_title, new.source_authors); END""",
                """CREATE TRIGGER annotations_fts_ad AFTER DELETE ON annotations BEGIN
                   INSERT INTO annotations_fts(annotations_fts, rowid, text, note, tags, source_title, source_authors)
                   VALUES('delete', old.id, old.text, old.note, old.tags, old.source_title, old.source_authors); END""",
                """CREATE TRIGGER annotations_fts_au AFTER UPDATE ON annotations BEGIN
                   INSERT INTO annotations_fts(annotations_fts, rowid, text, note, tags, source_title, source_authors)
                   VALUES('delete', old.id, old.text, old.note, old.tags, old.source_title, old.source_authors);
                   INSERT INTO annotations_fts(rowid, text, note, tags, source_title, source_authors)
                   VALUES (new.id, new.text, new.note, new.tags, new.source_title, new.source_authors); END""",
                "INSERT INTO annotations_fts(annotations_fts) VALUES('rebuild')",
            ):
                c.execute(stmt)
        # Ensure vocab_fts exists
        vfts_cols = {r["name"] for r in c.execute("PRAGMA table_info(vocab_fts)")}
        expected_vfts = {"word", "definition", "translation", "context_sentence", "notes", "tags", "source_title"}
        if not expected_vfts.issubset(vfts_cols) or not had_vocab_fts:
            for stmt in (
                "DROP TRIGGER IF EXISTS vocab_fts_ai",
                "DROP TRIGGER IF EXISTS vocab_fts_ad",
                "DROP TRIGGER IF EXISTS vocab_fts_au",
                "DROP TABLE IF EXISTS vocab_fts",
                """CREATE VIRTUAL TABLE vocab_fts USING fts5(
                   word, definition, translation, context_sentence, notes, tags, source_title,
                   content='vocab_items', content_rowid='id')""",
                """CREATE TRIGGER vocab_fts_ai AFTER INSERT ON vocab_items BEGIN
                   INSERT INTO vocab_fts(rowid, word, definition, translation, context_sentence, notes, tags, source_title)
                   VALUES (new.id, new.word, new.definition, new.translation, new.context_sentence, new.notes, new.tags, new.source_title); END""",
                """CREATE TRIGGER vocab_fts_ad AFTER DELETE ON vocab_items BEGIN
                   INSERT INTO vocab_fts(vocab_fts, rowid, word, definition, translation, context_sentence, notes, tags, source_title)
                   VALUES('delete', old.id, old.word, old.definition, old.translation, old.context_sentence, old.notes, old.tags, old.source_title); END""",
                """CREATE TRIGGER vocab_fts_au AFTER UPDATE ON vocab_items BEGIN
                   INSERT INTO vocab_fts(vocab_fts, rowid, word, definition, translation, context_sentence, notes, tags, source_title)
                   VALUES('delete', old.id, old.word, old.definition, old.translation, old.context_sentence, old.notes, old.tags, old.source_title);
                   INSERT INTO vocab_fts(rowid, word, definition, translation, context_sentence, notes, tags, source_title)
                   VALUES (new.id, new.word, new.definition, new.translation, new.context_sentence, new.notes, new.tags, new.source_title); END""",
                "INSERT INTO vocab_fts(vocab_fts) VALUES('rebuild')",
            ):
                c.execute(stmt)
        c.executescript(INDEXES)
        # at-least-one-admin invariant: an upgraded DB (everyone role='user') with
        # registration defaulting to 'approval' would deadlock — nobody could approve
        # or reach /api/admin/*. Promote the earliest ACTIVE account. (Debris
        # accounts left disabled can never be promoted.)
        if not c.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
            if c.execute("SELECT 1 FROM users WHERE status='active'").fetchone():
                c.execute("UPDATE users SET role='admin' "
                          "WHERE id=(SELECT MIN(id) FROM users WHERE status='active')")
        _bootstrap_admin(c)
        from . import settings as _settings  # lazy: settings imports db.conn
        _settings.seed_legacy_env(c)
        _seed_zlib_accounts(c)
    if DB_PATH.exists():
        os.chmod(DB_PATH, 0o600)


def _seed_zlib_accounts(c: sqlite3.Connection) -> None:
    """One-time migration: the single-account settings (zlib.email/password/domain)
    become account #1 of the pool. Settings keys stay (read-only legacy); the
    account row is the live truth afterwards. Runs only while the table is empty."""
    if c.execute("SELECT 1 FROM zlib_accounts LIMIT 1").fetchone():
        return
    email = c.execute("SELECT value FROM settings WHERE key='zlib.email'").fetchone()
    pwd = c.execute("SELECT value FROM settings WHERE key='zlib.password'").fetchone()
    if not (email and pwd and email["value"] and pwd["value"]):
        return
    dom = c.execute("SELECT value FROM settings WHERE key='zlib.domain'").fetchone()
    c.execute("INSERT INTO zlib_accounts(label, email, password, domain) VALUES(?,?,?,?)",
              ("", email["value"], pwd["value"], (dom["value"] if dom else "") or ""))
    print("bookplate: seeded Z-Library account pool from legacy settings", flush=True)


def _bootstrap_admin(c: sqlite3.Connection) -> None:
    """First boot on an empty DB: create the admin account. Password comes from
    BOOKPLATE_ADMIN_PASS, else generated (logged once + saved to a 0600 file).
    Runs only when the users table is empty — never touches existing accounts."""
    from .auth import hash_password  # lazy: auth imports db
    if c.execute("SELECT 1 FROM users").fetchone():
        return
    user = os.getenv("BOOKPLATE_ADMIN_USER", "admin").strip().lower() or "admin"
    pw = os.getenv("BOOKPLATE_ADMIN_PASS", "")
    generated = not pw
    if generated:
        pw = secrets.token_urlsafe(12)
    try:
        c.execute("INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
                  (user, hash_password(pw), "admin", "active"))
    except sqlite3.IntegrityError:
        return  # racing boot — the other process created it
    if generated:
        f = DATA_DIR / "initial_admin_password"
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(pw + "\n")
        print(f"\n=== Bookplate first boot: created admin user '{user}' ===\n"
              f"    password: {pw}\n"
              f"    (also saved to {f} — delete it after first login)", flush=True)
    else:
        print(f"bookplate: bootstrap admin '{user}' created (BOOKPLATE_ADMIN_PASS)", flush=True)
