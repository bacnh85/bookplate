# 05: Pass in-app confirmation dialog into Notebook and enforce zero native dialogs

**What to build:** Wire the app's in-app confirmation dialog into Notebook initialization so deleting highlights and vocabulary items never triggers browser-blocking native confirm dialogs, and extend static frontend checks to enforce zero native dialogs across all frontend modules.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Notebook accepts the in-app confirmation dialog port and uses it for both highlight deletion and vocabulary item deletion
- [x] Zero native browser confirm, alert, or prompt calls remain in Notebook or any other frontend module
- [x] Static frontend checks scan all frontend feature modules (not only the main app and reader scripts) to prevent future native dialog regressions
- [x] All existing frontend and backend test suites pass

## Comments

- Implemented in `566b11d` (`web/js/notebook.js`, `web/app.js`, `scripts/test_notebook_ui.mjs`, `scripts/test_phase3_ui.mjs`), merged into `feat/deepen-frontend-hotspots` at `223f54d`.
- Note: Parameter is named `confirmDialog` (not `confirm`) to keep static native-dialog checks clean.
