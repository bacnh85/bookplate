#!/usr/bin/env node
// Behavioral tests for shared Quote Card module (web/js/quote_card.js).
import assert from "node:assert/strict";

import {
  drawQuoteCard,
  fitQuoteLines,
  renderQuoteCard,
  wrapQuoteLines,
} from "../web/js/quote_card.js";

function parseFontPx(font) {
  const m = /(\d+(?:\.\d+)?)px/.exec(String(font || ""));
  return m ? Number(m[1]) : 16;
}

function charWidthUnits(ch) {
  const cp = ch.codePointAt(0);
  // Wide CJK / fullwidth / emoji approximation so wrapping tests reflect real glyph widths.
  if (
    (cp >= 0x2e80 && cp <= 0x9fff) ||
    (cp >= 0xac00 && cp <= 0xd7af) ||
    (cp >= 0xf900 && cp <= 0xfaff) ||
    (cp >= 0xff00 && cp <= 0xffef) ||
    cp >= 0x1f300
  ) {
    return 1.0;
  }
  return 0.55;
}

function makeStubCtx() {
  const calls = [];
  const state = {
    font: "16px Georgia, serif",
    fillStyle: "#000",
    strokeStyle: "#000",
    lineWidth: 1,
  };
  const measureText = (text) => {
    const px = parseFontPx(state.font);
    let units = 0;
    for (const ch of String(text || "")) units += charWidthUnits(ch);
    return { width: units * px };
  };
  return {
    calls,
    measureText,
    get font() { return state.font; },
    set font(v) { state.font = v; },
    get fillStyle() { return state.fillStyle; },
    set fillStyle(v) { state.fillStyle = v; },
    get strokeStyle() { return state.strokeStyle; },
    set strokeStyle(v) { state.strokeStyle = v; },
    get lineWidth() { return state.lineWidth; },
    set lineWidth(v) { state.lineWidth = v; },
    fillRect(x, y, w, h) {
      calls.push({ op: "fillRect", x, y, w, h, fillStyle: state.fillStyle });
    },
    strokeRect(x, y, w, h) {
      calls.push({
        op: "strokeRect",
        x,
        y,
        w,
        h,
        strokeStyle: state.strokeStyle,
        lineWidth: state.lineWidth,
      });
    },
    fillText(text, x, y, maxWidth) {
      calls.push({
        op: "fillText",
        text,
        x,
        y,
        maxWidth,
        fillStyle: state.fillStyle,
        font: state.font,
      });
    },
  };
}

function hasLoneSurrogate(str) {
  for (let i = 0; i < str.length; i++) {
    const code = str.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = str.charCodeAt(i + 1);
      if (!(next >= 0xdc00 && next <= 0xdfff)) return true;
      i++;
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      return true;
    }
  }
  return false;
}

// 1. wrapQuoteLines: empty, ASCII, multi-paragraph
{
  const ctx = makeStubCtx();
  ctx.font = "20px Georgia, serif";
  assert.deepEqual(wrapQuoteLines(ctx, "", 200), []);
  assert.deepEqual(wrapQuoteLines(ctx, null, 200), []);
  assert.deepEqual(wrapQuoteLines(ctx, "   \n\r\n  ", 200), []);

  const asciiLines = wrapQuoteLines(ctx, "Reading is to the mind what exercise is to the body.", 180);
  assert.ok(asciiLines.length > 1, "ASCII sentence should wrap across multiple lines");
  for (const line of asciiLines) {
    assert.ok(ctx.measureText(line).width <= 180, `line exceeds maxWidth: ${line}`);
  }
  assert.equal(asciiLines.join(" "), "Reading is to the mind what exercise is to the body.");

  const paras = wrapQuoteLines(ctx, "First paragraph.\r\n\r\nSecond paragraph.\n\nThird.", 400);
  assert.deepEqual(paras, ["First paragraph.", "Second paragraph.", "Third."]);
}

// 2. wrapQuoteLines: CJK, Thai, long unbroken token, emoji surrogate safety
{
  const ctx = makeStubCtx();
  ctx.font = "20px Georgia, serif";

  const cjk = "读书破万卷下笔如有神书山有路勤为径学海无涯苦作舟";
  const cjkLines = wrapQuoteLines(ctx, cjk, 120);
  assert.ok(cjkLines.length >= 3, "CJK text without spaces must wrap by character");
  assert.equal(cjkLines.join(""), cjk);
  for (const line of cjkLines) {
    assert.ok(ctx.measureText(line).width <= 120, `CJK line exceeds maxWidth: ${line}`);
  }

  const thai = "การอ่านหนังสือช่วยเปิดโลกทัศน์ให้กว้างขึ้นและสร้างจินตนาการ";
  const thaiLines = wrapQuoteLines(ctx, thai, 140);
  assert.ok(thaiLines.length >= 3, "Thai text without spaces must wrap by character");
  assert.equal(thaiLines.join(""), thai);
  for (const line of thaiLines) {
    assert.ok(ctx.measureText(line).width <= 140, `Thai line exceeds maxWidth: ${line}`);
  }

  const unbroken = "supercalifragilisticexpialidocious1234567890";
  const unbrokenLines = wrapQuoteLines(ctx, unbroken, 120);
  assert.ok(unbrokenLines.length >= 3, "long unbroken token must wrap");
  assert.equal(unbrokenLines.join(""), unbroken);
  for (const line of unbrokenLines) {
    assert.ok(ctx.measureText(line).width <= 120, `token line exceeds maxWidth: ${line}`);
  }

  // Tiny maxWidth still terminates with one code point per line
  const tiny = wrapQuoteLines(ctx, "abc", 1);
  assert.deepEqual(tiny, ["a", "b", "c"]);

  // Emoji surrogate pairs must never split
  const emojis = "📚📖✨🔖📝💡";
  const emojiLines = wrapQuoteLines(ctx, emojis, 45);
  assert.equal(emojiLines.join(""), emojis);
  for (const line of emojiLines) {
    assert.equal(hasLoneSurrogate(line), false, `lone surrogate in ${line}`);
  }
}

// 3. fitQuoteLines: sizing, minFontSize floor, ASCII & CJK truncation
{
  const ctx = makeStubCtx();
  const shortFit = fitQuoteLines(ctx, "Less is more.", 888, 560);
  assert.equal(shortFit.fontSize, 42);
  assert.equal(shortFit.lineH, Math.round(42 * 1.44));
  assert.equal(shortFit.truncated, false);
  assert.deepEqual(shortFit.lines, ["Less is more."]);

  const mediumQuote = Array(18).fill("The quiet library holds a thousand worlds.").join(" ");
  const medFit = fitQuoteLines(ctx, mediumQuote, 888, 560);
  assert.ok(medFit.fontSize < 42 && medFit.fontSize >= 22, `unexpected fontSize ${medFit.fontSize}`);
  assert.equal(medFit.truncated, false);
  assert.ok(medFit.lines.length * medFit.lineH <= 560);

  const longAscii = Array(120).fill("reading books expands imagination").join(" ");
  const longFit = fitQuoteLines(ctx, longAscii, 888, 560);
  assert.equal(longFit.fontSize, 22, "fontSize must floor at minFontSize (22)");
  assert.equal(longFit.truncated, true);
  assert.equal(longFit.lines.length, Math.max(1, Math.floor(560 / longFit.lineH)));
  const lastAscii = longFit.lines[longFit.lines.length - 1];
  assert.ok(lastAscii.endsWith("…"), "truncated ASCII line must end with ellipsis");
  ctx.font = `${longFit.fontSize}px Georgia, 'Times New Roman', serif`;
  assert.ok(ctx.measureText(lastAscii).width <= 888, "truncated ASCII line must fit maxWidth");

  const longCjk = "学而不思则罔思而不学则殆".repeat(80);
  const cjkFit = fitQuoteLines(ctx, longCjk, 888, 560);
  assert.equal(cjkFit.fontSize, 22);
  assert.equal(cjkFit.truncated, true);
  const lastCjk = cjkFit.lines[cjkFit.lines.length - 1];
  assert.ok(lastCjk.endsWith("…"), "truncated CJK line must end with ellipsis");
  assert.ok(lastCjk.length > 10, "CJK truncation must not erase the entire last line");
  ctx.font = `${cjkFit.fontSize}px Georgia, 'Times New Roman', serif`;
  assert.ok(ctx.measureText(lastCjk).width <= 888, "truncated CJK line must fit maxWidth");
  assert.equal(hasLoneSurrogate(lastCjk), false);

  const customFit = fitQuoteLines(ctx, "One two three four five six.", 888, 560, {
    maxFontSize: 36,
    minFontSize: 20,
    step: 4,
    lineHeightRatio: 1.5,
  });
  assert.equal(customFit.fontSize, 36);
  assert.equal(customFit.lineH, 54);
  assert.equal(customFit.truncated, false);

  // Empty text with maxHeight <= 0 must not crash on shown[shown.length - 1]
  for (const h of [0, -10]) {
    const emptyFit = fitQuoteLines(ctx, "", 888, h);
    assert.deepEqual(emptyFit.lines, []);
    assert.equal(emptyFit.truncated, false);
  }
}

// 4. drawQuoteCard: Bookplate styling, defaults, title clipping, optional author
{
  const ctx = makeStubCtx();
  const longTitle = "A".repeat(95);
  const longAuthor = "B".repeat(95);
  const result = drawQuoteCard(ctx, {
    text: "To be, or not to be.",
    title: longTitle,
    author: longAuthor,
  });
  assert.equal(result.truncated, false);

  const bg = ctx.calls.find((c) => c.op === "fillRect" && c.w === 1080 && c.h === 1080);
  assert.ok(bg && bg.fillStyle === "#F6F3EC", "must paint warm paper background");

  const border = ctx.calls.find((c) => c.op === "strokeRect");
  assert.deepEqual(
    { x: border.x, y: border.y, w: border.w, h: border.h, strokeStyle: border.strokeStyle, lineWidth: border.lineWidth },
    { x: 44, y: 44, w: 992, h: 992, strokeStyle: "#D8CFC0", lineWidth: 2 },
  );

  const topRule = ctx.calls.find((c) => c.op === "fillRect" && c.x === 96 && c.y === 88);
  assert.ok(topRule && topRule.w === 72 && topRule.h === 4 && topRule.fillStyle === "#7C2D2D");

  const botRule = ctx.calls.find((c) => c.op === "fillRect" && c.x === 96 && c.y === 1080 - 236);
  assert.ok(botRule && botRule.w === 56 && botRule.h === 3 && botRule.fillStyle === "#7C2D2D");

  const texts = ctx.calls.filter((c) => c.op === "fillText");
  assert.ok(texts.some((t) => t.text === "“" && t.x === 92 && t.y === 196 && t.fillStyle === "#7C2D2D"));
  assert.ok(texts.some((t) => t.text === "To be, or not to be." && t.fillStyle === "#26221C"));
  assert.ok(texts.some((t) => t.text === "A".repeat(70) && t.x === 96 && t.y === 1080 - 178));
  assert.ok(texts.some((t) => t.text === "B".repeat(70) && t.x === 96 && t.y === 1080 - 138 && t.fillStyle === "#5C5549"));
  assert.ok(texts.some((t) => t.text === "BOOKPLATE" && t.x === 96 && t.y === 1080 - 82 && t.fillStyle === "#7C2D2D"));

  // Empty title defaults to "Untitled" and empty author is omitted
  const ctx2 = makeStubCtx();
  drawQuoteCard(ctx2, { text: "Quiet.", title: "", author: "" });
  const texts2 = ctx2.calls.filter((c) => c.op === "fillText");
  assert.ok(texts2.some((t) => t.text === "Untitled" && t.y === 1080 - 178));
  assert.equal(texts2.some((t) => t.y === 1080 - 138), false);
}

// 5. renderQuoteCard: delegates canvas creation and sets 1080x1080
{
  const ctx = makeStubCtx();
  const fakeCanvas = {
    width: 0,
    height: 0,
    getContext(kind) {
      assert.equal(kind, "2d");
      return ctx;
    },
  };
  let received = null;
  const out = renderQuoteCard("Hello world", "Title", "Author", {
    createCanvas(w, h) {
      received = { w, h };
      return fakeCanvas;
    },
  });
  assert.equal(out, fakeCanvas);
  assert.deepEqual(received, { w: 1080, h: 1080 });
  assert.equal(fakeCanvas.width, 1080);
  assert.equal(fakeCanvas.height, 1080);
  assert.ok(ctx.calls.some((c) => c.op === "fillText" && c.text === "Hello world"));
  assert.ok(ctx.calls.some((c) => c.op === "fillText" && c.text === "BOOKPLATE"));
}

console.log("test_quote_card.mjs: PASS");
