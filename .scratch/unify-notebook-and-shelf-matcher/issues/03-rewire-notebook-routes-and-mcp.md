# 03: Rewire HTTP routes, AI search, and MCP tools onto Notebook and clean up reader tools

**What to build:** Rewire annotation CRUD and export HTTP routes, the **Notebook** router, **AI Assistant** notebook search, and all 14 MCP **Notebook**/**Annotation**/vocabulary/**Daily Review** tools thinly onto the unified **Notebook** domain module, removing unrelated annotation export code from the reader-tools router and deleting the final lazy runtime lookups from MCP.

**Blocked by:** 02: Build transport-agnostic Notebook & Annotations domain module with unified exporters

**Status:** resolved

- [x] Annotation CRUD and Markdown/Obsidian/JSON export HTTP endpoints delegate thinly to the **Notebook** domain module
- [x] Readwise JSON annotation export route moves out of the reader-tools router so reader tools holds only fonts, TTS, and translation endpoints
- [x] **Notebook** HTTP router and **AI Assistant** notebook search delegate thinly to the **Notebook** domain module
- [x] All 14 MCP **Annotation**, **Notebook**, vocabulary, and **Daily Review** tools invoke the **Notebook** domain module directly, eliminating response-body unwrapping and the final lazy runtime route lookups in MCP
- [x] All backend, annotation, notebook, reader-tools, MCP, and lint checks pass

## Comments

- Implemented in `eb881e3` (`app/main.py`, `app/routers/reader_tools.py`, `app/routers/notebook.py`, `app/mcp_server.py`, `scripts/test_architecture.py`, `scripts/test_annotations.py`, `scripts/test_notebook.py`), fast-forward merged onto `feat/unify-notebook-and-shelf-matcher`. Slimmed `app/routers/notebook.py` from 1,567 to 265 lines, moved `GET /api/annotations/export.json` into `app/main.py` (leaving only fonts/TTS/translation in `reader_tools.py`), removed 14 lazy lookups across 13 MCP tool functions, and shrank `ALLOWED_MCP_LAZY_FUNCS` from 21 to 8 (only the out-of-scope Reading Activity tools remain).
- Code-review fix pass (`d066ff2`) verified MCP `save_vocab` rejects over-long fields (including `tags > 500`) via domain `ValidationError`.
