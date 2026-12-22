/* Pure helpers for Book Store search state, deduplication, and formatting. */

export const STORE_EXTS = ["epub", "pdf", "mobi", "azw", "azw3", "prc", "fb2", "cbz"];
export const STORE_MAX_EMPTY_SKIPS = 3;

export function validateStoreExt(ext) {
  const v = String(ext ?? "").trim().toLowerCase();
  return STORE_EXTS.includes(v) ? v : "";
}

export function rowSource(r) {
  const s = r && r.source;
  if (s === "libgen") return "libgen";
  if (s === "zlibrary" || s === "zlib") return "zlib";
  return "zlib";
}

export function normDedupText(s) {
  return String(s ?? "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
}

export function storeDedupKeys(r) {
  if (!r || typeof r !== "object") return [];
  const keys = [];
  const rid = String(r.id ?? "").trim();
  const src = rowSource(r);
  if (rid) keys.push(`${src}:${rid.toLowerCase()}`);
  const md5 = String(r.md5 ?? "").trim().toLowerCase();
  if (/^[a-f0-9]{32}$/.test(md5)) keys.push(`md5:${md5}`);
  else if (/^[a-f0-9]{32}$/i.test(rid)) keys.push(`md5:${rid.toLowerCase()}`);
  const title = normDedupText(r.name);
  if (title) {
    const firstAuthor = normDedupText(String(r.authors ?? "").split(",", 1)[0]);
    const ext = String(r.extension ?? "").trim().toLowerCase();
    keys.push(`meta:${title}|${firstAuthor}|${ext}`);
  }
  return keys;
}

export function filterNewStoreRows(rows, seenSet) {
  if (!Array.isArray(rows)) return [];
  const fresh = [];
  for (const r of rows) {
    if (!r || typeof r !== "object") continue;
    const keys = storeDedupKeys(r);
    const dup = keys.some((k) => seenSet.has(k));
    for (const k of keys) seenSet.add(k);
    if (dup) continue;
    fresh.push(r);
  }
  return fresh;
}

export function normalizeTotalPages(totalPages) {
  return Number.isInteger(totalPages) && totalPages >= 1 ? totalPages : null;
}

export function formatStoreStatus({
  query,
  loading,
  loadingPage,
  page,
  totalPages,
  resultCount,
  hasMore,
}) {
  if (!String(query ?? "").trim()) return "";
  if (loading) {
    if (page === 0) return "Searching…";
    const nextPage = loadingPage || page + 1;
    return `${resultCount} result${resultCount === 1 ? "" : "s"} · Loading page ${nextPage}…`;
  }
  if (page > 0) {
    if (resultCount === 0 && !hasMore) return "";
    const totalSuffix = totalPages && page <= totalPages ? ` of ${totalPages}` : "";
    return `${resultCount} result${resultCount === 1 ? "" : "s"} · Page ${page}${totalSuffix}`;
  }
  return "";
}

export function formatPartialErrors(errors, page, sourcesMap) {
  if (!errors || typeof errors !== "object") return "";
  const entries = Object.entries(errors);
  if (!entries.length) return "";
  const msgs = entries.map(([k, v]) => {
    const label = k === "zlibrary"
      ? "Z-Library"
      : (sourcesMap && Object.hasOwn(sourcesMap, k) ? sourcesMap[k]?.label : k) || k;
    return `${label}: ${v}`;
  });
  return `Partial results on page ${page} — ${msgs.join(" · ")}`;
}
