/* Safe DOM-only Markdown renderer (no innerHTML). */

export function appendInlineMd(parent, str) {
  const re = /`([^`\n]+)`|\*\*([^*\n]+)\*\*|\*([^*\n]+)\*|\[([^\]\n]+)\]\(([^)\s]+)\)/g;
  let last = 0, m;
  while ((m = re.exec(str))) {
    if (m.index > last) parent.append(document.createTextNode(str.slice(last, m.index)));
    if (m[1] != null) {
      const el = document.createElement("code"); el.textContent = m[1]; parent.append(el);
    } else if (m[2] != null) {
      const el = document.createElement("strong"); el.textContent = m[2]; parent.append(el);
    } else if (m[3] != null) {
      const el = document.createElement("em"); el.textContent = m[3]; parent.append(el);
    } else if (m[4] != null) {
      if (/^https?:\/\//i.test(m[5])) {
        const a = document.createElement("a");
        a.href = m[5]; a.textContent = m[4];
        a.target = "_blank"; a.rel = "noopener noreferrer";
        parent.append(a);
      } else {
        parent.append(document.createTextNode(`${m[4]} (${m[5]})`));
      }
    }
    last = m.index + m[0].length;
  }
  if (last < str.length) parent.append(document.createTextNode(str.slice(last)));
}

export function renderMarkdownDOM(text) {
  const frag = document.createDocumentFragment();
  const parts = String(text || "").split(/(```[\s\S]*?```)/g);
  for (const part of parts) {
    if (!part) continue;
    if (part.startsWith("```") && part.endsWith("```") && part.length >= 6) {
      const pre = document.createElement("pre");
      const code = document.createElement("code");
      code.textContent = part.slice(3, -3).replace(/^[a-zA-Z0-9_-]*\n/, "");
      pre.append(code);
      frag.append(pre);
      continue;
    }
    const lines = part.split("\n");
    let list = null, listTag = "";
    const flushList = () => { if (list) { frag.append(list); list = null; listTag = ""; } };
    for (const rawLine of lines) {
      const line = rawLine.trimEnd();
      const hm = /^(#{1,3})\s+(.+)$/.exec(line);
      const um = /^\s*[-*]\s+(.+)$/.exec(line);
      const om = /^\s*\d+\.\s+(.+)$/.exec(line);
      if (hm) {
        flushList();
        const h = document.createElement(hm[1].length === 1 ? "h4" : "h5");
        appendInlineMd(h, hm[2]);
        frag.append(h);
      } else if (um) {
        if (listTag !== "ul") { flushList(); list = document.createElement("ul"); listTag = "ul"; }
        const li = document.createElement("li"); appendInlineMd(li, um[1]); list.append(li);
      } else if (om) {
        if (listTag !== "ol") { flushList(); list = document.createElement("ol"); listTag = "ol"; }
        const li = document.createElement("li"); appendInlineMd(li, om[1]); list.append(li);
      } else if (!line.trim()) {
        flushList();
      } else {
        flushList();
        const p = document.createElement("p");
        appendInlineMd(p, line);
        frag.append(p);
      }
    }
    flushList();
  }
  return frag;
}
