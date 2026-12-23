/* Shared 1080x1080 Bookplate quote-card renderer with CJK/Thai/token wrapping. */

const BODY_FONT_FAMILY = "Georgia, 'Times New Roman', serif";
const SANS_FONT_FAMILY = "system-ui, -apple-system, 'Segoe UI', sans-serif";

function splitLongToken(ctx, token, maxWidth, lines) {
  let chunk = "";
  for (const ch of [...token]) {
    if (ctx.measureText(chunk + ch).width > maxWidth && chunk) {
      lines.push(chunk);
      chunk = ch;
    } else {
      chunk += ch;
    }
  }
  return chunk;
}

export function wrapQuoteLines(ctx, text, maxWidth) {
  const paras = String(text || "").split(/\r?\n+/);
  const lines = [];
  const startLineWithWord = (word) =>
    ctx.measureText(word).width <= maxWidth ? word : splitLongToken(ctx, word, maxWidth, lines);
  for (const para of paras) {
    const words = para.trim().split(/\s+/).filter(Boolean);
    if (!words.length) continue;
    let cur = "";
    for (const word of words) {
      if (!cur) {
        cur = startLineWithWord(word);
        continue;
      }
      const next = `${cur} ${word}`;
      if (ctx.measureText(next).width <= maxWidth) {
        cur = next;
      } else {
        lines.push(cur);
        cur = startLineWithWord(word);
      }
    }
    if (cur) lines.push(cur);
  }
  return lines;
}

export function fitQuoteLines(ctx, text, maxWidth, maxHeight, opts = {}) {
  const {
    maxFontSize = 42,
    minFontSize = 22,
    step = 2,
    lineHeightRatio = 1.44,
    fontFamily = BODY_FONT_FAMILY,
  } = opts;

  let fontSize = maxFontSize;
  let lineH = Math.round(fontSize * lineHeightRatio);
  let lines = [];

  for (;;) {
    ctx.font = `${fontSize}px ${fontFamily}`;
    lineH = Math.round(fontSize * lineHeightRatio);
    lines = wrapQuoteLines(ctx, text, maxWidth);
    if (lines.length * lineH <= maxHeight) {
      return { fontSize, lineH, lines, truncated: false };
    }
    if (fontSize <= minFontSize) break;
    fontSize = Math.max(minFontSize, fontSize - step);
  }

  const maxLines = Math.max(1, Math.floor(maxHeight / lineH));
  const shown = lines.slice(0, maxLines);
  if (!shown.length) {
    return { fontSize, lineH, lines: [], truncated: false };
  }
  const chars = [...shown[shown.length - 1].trimEnd()];
  while (chars.length && ctx.measureText(`${chars.join("").trimEnd()}…`).width > maxWidth) {
    chars.pop();
  }
  shown[shown.length - 1] = `${chars.join("").trimEnd()}…`;
  return { fontSize, lineH, lines: shown, truncated: true };
}

export function drawQuoteCard(ctx, { text, title = "", author = "", width = 1080, height = 1080 }) {
  const W = width;
  const H = height;

  ctx.fillStyle = "#F6F3EC";
  ctx.fillRect(0, 0, W, H);

  ctx.strokeStyle = "#D8CFC0";
  ctx.lineWidth = 2;
  ctx.strokeRect(44, 44, W - 88, H - 88);

  ctx.fillStyle = "#7C2D2D";
  ctx.fillRect(96, 88, 72, 4);
  ctx.font = `bold 96px ${BODY_FONT_FAMILY}`;
  ctx.fillText("“", 92, 196);

  const maxW = W - 192;
  const maxTextH = Math.max(1, H - 520);
  const fitted = fitQuoteLines(ctx, text, maxW, maxTextH);

  ctx.fillStyle = "#26221C";
  const blockH = fitted.lines.length * fitted.lineH;
  let y = Math.max(230, 210 + Math.floor((maxTextH - blockH) / 2)) + fitted.fontSize;
  for (const line of fitted.lines) {
    ctx.fillText(line, 96, y);
    y += fitted.lineH;
  }

  ctx.fillStyle = "#7C2D2D";
  ctx.fillRect(96, H - 236, 56, 3);

  ctx.fillStyle = "#26221C";
  ctx.font = `bold 30px ${BODY_FONT_FAMILY}`;
  const titleStr = (title || "Untitled").slice(0, 70);
  ctx.fillText(titleStr, 96, H - 178, maxW);

  if (author) {
    ctx.fillStyle = "#5C5549";
    ctx.font = `24px ${SANS_FONT_FAMILY}`;
    ctx.fillText(String(author).slice(0, 70), 96, H - 138, maxW);
  }

  ctx.fillStyle = "#7C2D2D";
  ctx.font = `600 18px ${SANS_FONT_FAMILY}`;
  ctx.fillText("BOOKPLATE", 96, H - 82);
  return fitted;
}

export function renderQuoteCard(text, title = "", author = "", { createCanvas } = {}) {
  const W = 1080;
  const H = 1080;
  const canvas = createCanvas ? createCanvas(W, H) : document.createElement("canvas");
  canvas.width = W;
  canvas.height = H;
  const ctx = canvas.getContext("2d");
  drawQuoteCard(ctx, { text, title, author, width: W, height: H });
  return canvas;
}
