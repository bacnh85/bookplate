import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

// 1. Runtime ES module checks: web/js/utils.js & web/js/markdown.js
const utils = await import("../web/js/utils.js");
assert.equal(utils.fmtBytes(1500), "2 kB");
assert.equal(utils.fmtBytes(2_500_000), "2.5 MB");
assert.equal(utils.safeHttpUrl("https://example.org/cover.jpg"), "https://example.org/cover.jpg");
assert.equal(utils.safeHttpUrl("javascript:alert(1)"), "");
assert.equal(utils.safeHttpUrl("data:text/html,<script>"), "");

class MockNode {
  constructor(tag, text = null) {
    this.tag = tag;
    this.text = text;
    this.children = [];
  }
  set textContent(v) {
    this.text = String(v);
    this.children = [];
  }
  get textContent() {
    if (this.children.length) return this.children.map((c) => c.textContent).join("");
    return this.text ?? "";
  }
  append(...nodes) {
    for (const n of nodes) this.children.push(typeof n === "string" ? new MockNode("#text", n) : n);
  }
}

globalThis.document = {
  createElement: (tag) => new MockNode(tag),
  createTextNode: (text) => new MockNode("#text", text),
  createDocumentFragment: () => new MockNode("#fragment"),
};

const { renderMarkdownDOM } = await import("../web/js/markdown.js");
const mdFrag = renderMarkdownDOM(
  "# Heading\n\n- **Bold** and *italic* `code`\n- [Safe](https://example.com) and [Bad](javascript:alert(1))\n\n```js\n<script>alert(1)</script>\n```"
);
const tags = mdFrag.children.map((c) => c.tag);
assert.deepEqual(tags, ["h4", "ul", "pre"]);
const listHtmlText = mdFrag.children[1].textContent;
assert.ok(listHtmlText.includes("Bad (javascript:alert(1))"), "non-http links rendered as text, not <a>");
const links = [];
(function walk(node) {
  if (node.tag === "a") links.push(node);
  for (const c of node.children || []) walk(c);
})(mdFrag);
assert.equal(links.length, 1);
assert.equal(links[0].href, "https://example.com");
assert.equal(links[0].rel, "noopener noreferrer");

// 2. Phase 4 UI & workflow assertions
const indexHtml = read("web/index.html");
const appJs = read("web/app.js");
const swJs = read("web/sw.js");
const dockerfile = read("Dockerfile");
const workflow = read(".github/workflows/docker.yml");

for (const id of [
  "home-goals", "goals-dialog", "goal-books-year", "goal-daily-minutes",
  "nav-trash", "trash-dialog", "trash-list", "trash-empty-btn",
  "set-ingest-enabled", "admin-backup-btn", "admin-gc-scan", "admin-gc-run", "admin-audit-list",
]) {
  assert.ok(indexHtml.includes(`id="${id}"`), `index.html missing #${id}`);
}

assert.ok(/from "\/js\/utils\.js\?v=\d+"/.test(appJs) && /from "\/js\/markdown\.js\?v=\d+"/.test(appJs),
  "app.js imports extracted ES modules");
assert.ok(appJs.includes("/api/goals") && appJs.includes("/api/trash") && appJs.includes("/api/admin/gc") && appJs.includes("/api/admin/audit"),
  "app.js wires goals, trash, GC, and audit endpoints");
assert.ok(appJs.includes("?trash=1") && appJs.includes("Move to Trash"), "book menu includes soft-delete to Trash");

assert.ok(/const VERSION = "bookplate-v(?:8|9|\d{2,})";/.test(swJs) && swJs.includes('"/js/utils.js"') && swJs.includes('"/js/markdown.js"'),
  "sw.js precaches extracted JS modules on >=v8");
assert.ok(swJs.includes("koreader") && swJs.includes("health") && swJs.includes("trash"),
  "sw.js excludes health, koreader, and trash endpoints from API cache");

assert.ok(dockerfile.includes("/api/health"), "Dockerfile HEALTHCHECK uses /api/health");
assert.ok(workflow.includes("unit-tests:") && workflow.includes("needs: [unit-tests, test]"),
  "GitHub Actions workflow gates publish on unit-tests and test");

console.log("phase4 UI checks passed");
