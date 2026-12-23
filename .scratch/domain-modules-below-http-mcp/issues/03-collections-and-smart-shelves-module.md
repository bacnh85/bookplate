# 03: Extract Collections & Smart Shelves domain module and eliminate sideways router imports

**What to build:** A transport-agnostic **Collection** and **Smart Shelf** domain module owning collection CRUD/membership and smart-shelf rule compilation, preview, evaluation, and CRUD — eliminating sideways router imports from Kobo and OPDS and duplicate pre-checks in MCP.

**Blocked by:** 01: Introduce domain error hierarchy, unified API token resolver, and FastAPI error mapping

**Status:** resolved

- [x] Collections & Smart Shelves domain module owns collection CRUD, book membership updates, and smart-shelf rule validation, preview, evaluation, and CRUD with zero FastAPI dependencies
- [x] Kobo and OPDS routers depend downward on the domain module rather than importing the smart-shelves HTTP router sideways
- [x] HTTP routers and MCP tools delegate directly to the domain module, removing collection/smart-shelf lazy lookups, Pydantic cross-imports, and duplicated ownership pre-checks in MCP
- [x] Behavioral tests verify collection permissions and smart-shelf rule evaluation directly on SQLite
- [x] All existing backend, Kobo, OPDS, smart-shelf, and MCP test suites pass
