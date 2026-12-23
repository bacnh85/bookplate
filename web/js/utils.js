/* Shared frontend utility helpers. */

export const lsGet = (k) => { try { return localStorage.getItem(k); } catch { return null; } };
export const lsSet = (k, v) => { try { localStorage.setItem(k, v); } catch {} };

export const fmtBytes = (n) => n == null ? "" : n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB`
  : n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB` : `${Math.round(n / 1e3)} kB`;

export const safeHttpUrl = (u) => (/^https?:\/\//i.test(String(u || "")) ? String(u) : "");

export function toast(msg, kind = "info") {
  const box = document.querySelector("#toast-region");
  if (!box) return;
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.setAttribute("role", kind === "error" ? "alert" : "status");
  el.textContent = msg;
  const drop = () => {
    el.remove();
    if (!box.childElementCount) { try { box.hidePopover?.(); } catch {} }
  };
  el.onclick = drop;
  box.append(el);
  try { box.showPopover?.(); } catch {}
  setTimeout(drop, 3500);
}

export function nextSeriesNumber(books) {
  const nums = (books || [])
    .map((b) => (b && b.series_index != null && b.series_index !== "" ? Number(b.series_index) : NaN))
    .filter((n) => Number.isFinite(n) && n > 0);
  if (!nums.length) return null;
  const ints = new Set(nums.map((n) => Math.floor(n)).filter((n) => n >= 1));
  if (!ints.size) return 1;
  const maxInt = Math.max(...ints);
  for (let i = 1; i <= maxInt; i++) {
    if (!ints.has(i)) return i;
  }
  return maxInt + 1;
}
