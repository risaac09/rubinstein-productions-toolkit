// Gap reveal. Every pixel is a pure function of the goToTime timestamp and the action
// schedule; the timings and curves below match motion.json. No timers, no randomness,
// no animation objects. Reveals words or characters progressively in place so lines
// never jump mid-sentence, with an optional highlighted keyword accent.

const CURVES = { out: [0.16, 1, 0.3, 1], exhale: [0.45, 0, 0.2, 1], inOut: [0.65, 0, 0.35, 1] };
const BUILD = { plate: 167, rule: 250, revealStart: 83, reveal: 917, rise: 10 };
const STOP = 416;

// Cubic-bezier easing (CSS order), solved by bisection so it is exact and history-free.
function bezier([x1, y1, x2, y2], x) {
  if (x <= 0) return 0;
  if (x >= 1) return 1;
  const at = (a, b, s) => 3 * a * s * (1 - s) * (1 - s) + 3 * b * s * s * (1 - s) + s * s * s;
  let lo = 0, hi = 1;
  for (let i = 0; i < 40; i++) {
    const mid = (lo + hi) / 2;
    if (at(x1, x2, mid) < x) lo = mid; else hi = mid;
  }
  return at(y1, y2, (lo + hi) / 2);
}
const ease = (name, ms, start, dur) => bezier(CURVES[name], (ms - start) / dur);
const esc = (s) => String(s ?? "");
const normWord = (w) => w.replace(/^[^a-z0-9]+|[^a-z0-9]+$/gi, "").toLowerCase();
function hexRgba(hex, a) {
  const m = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(hex);
  if (!m) return `rgba(200,146,58,${a.toFixed(4)})`;
  return `rgba(${parseInt(m[1], 16)},${parseInt(m[2], 16)},${parseInt(m[3], 16)},${a.toFixed(4)})`;
}

class GapReveal extends HTMLElement {
  constructor() {
    super();
    this._schedule = [];
    this._state = { text: "THE GAP BETWEEN SAYING AND DOING", highlight: "GAP", mode: "word", accentColor: "#c8923a" };
    this._ms = 0;
    this._sig = "";
    this._tokens = [];
    this._highlights = [];
    const root = this.attachShadow({ mode: "open" });
    root.innerHTML = `<style>
      :host{position:absolute;inset:0;display:block;overflow:hidden}
      .plate{position:absolute;background:#1a1412}
      .rule{position:absolute;background:#c8923a}
      .progress{position:absolute;background:#c8923a}
      .text{position:absolute;color:#faf8f5;font-family:'EB Garamond','Source Serif 4',Georgia,serif;font-weight:700;text-transform:uppercase;letter-spacing:.02em;line-height:1.26;overflow:hidden;box-sizing:border-box}
      .wd{display:inline-block;white-space:nowrap}
      .tok{display:inline-block}
      .hl{box-sizing:border-box}
    </style>
    <div class="plate" data-layer="plate"></div>
    <div class="rule" data-layer="rule"></div>
    <div class="progress" data-layer="progress"></div>
    <div class="text" data-layer="text"></div>`;
    for (const k of ["plate", "rule", "progress", "text"]) this["_" + k] = root.querySelector("." + k);
  }
  async load(p) { this._state = { ...this._state, ...(p?.data ?? {}) }; this._ms = 0; this._setFrame(0); return { statusCode: 200 }; }
  async dispose() { return { statusCode: 200 }; }
  async playAction() { return { statusCode: 200 }; }
  async stopAction() { return { statusCode: 200 }; }
  async customAction() { return { statusCode: 200 }; }
  async updateAction(p) {
    this._state = { ...this._state, ...(p?.data ?? {}) };
    this._setFrame(this._ms, this._schedule);
    return { statusCode: 200 };
  }
  async setActionsSchedule(p) {
    this._schedule = (p?.schedule ?? []).slice().sort((a, b) => a.timestamp - b.timestamp);
    return { statusCode: 200 };
  }
  async goToTime(p) {
    const seconds = p.timestamp / 1000;
    this._setFrame(seconds * 1000, this._schedule);
    return { statusCode: 200 };
  }

  _rebuildTokens(text, highlight, mode) {
    const sig = JSON.stringify([text, highlight, mode]);
    if (sig === this._sig) return;
    this._sig = sig;
    this._text.textContent = "";
    this._tokens = [];
    this._highlights = [];
    const words = text.trim().split(/\s+/).filter(Boolean);
    const hl = normWord(highlight.trim());
    words.forEach((word, wi) => {
      if (wi > 0) this._text.appendChild(document.createTextNode(" "));
      const isHl = hl !== "" && normWord(word) === hl;
      if (mode === "char") {
        const wd = document.createElement("span");
        wd.className = isHl ? "wd hl" : "wd";
        const firstIdx = this._tokens.length;
        if (isHl) {
          wd.setAttribute("data-layer", "highlight");
          this._highlights.push({ el: wd, idx: firstIdx });
        }
        for (const ch of Array.from(word)) {
          const sp = document.createElement("span");
          sp.className = "tok";
          sp.textContent = ch;
          wd.appendChild(sp);
          this._tokens.push(sp);
        }
        this._text.appendChild(wd);
      } else {
        const sp = document.createElement("span");
        sp.className = isHl ? "tok wd hl" : "tok wd";
        sp.textContent = word;
        const idx = this._tokens.length;
        if (isHl) {
          sp.setAttribute("data-layer", "highlight");
          this._highlights.push({ el: sp, idx });
        }
        this._text.appendChild(sp);
        this._tokens.push(sp);
      }
    });
  }

  _setFrame(ms, schedule = this._schedule) {
    this._ms = ms;
    const due = schedule.filter((e) => e.timestamp <= ms);
    const data = { ...this._state };
    for (const e of due) if (e.action.type === "updateAction") Object.assign(data, e.action.params?.data);
    const play = due.filter((e) => e.action.type === "playAction").pop();
    const stop = play && due.find((e) => e.action.type === "stopAction" && e.timestamp > play.timestamp);

    const W = this.clientWidth || window.innerWidth, H = this.clientHeight || window.innerHeight;
    const port = H > W;
    const land = W > H;
    const s = port ? W / 1080 : H / 1080;
    const text = esc(data.text).trim();
    const highlight = esc(data.highlight).trim();
    const mode = data.mode === "char" ? "char" : "word";
    const accent = esc(data.accentColor) || "#c8923a";

    this._rebuildTokens(text, highlight, mode);

    const pw = land ? Math.min(W * 0.84, 1440 * s) : W * 0.84;
    const left = (W - pw) / 2;
    const padX = 40 * s, padY = 34 * s, ruleW = 8 * s, progH = Math.max(2, 4 * s);
    const tw = pw - ruleW - padX * 2;
    const maxTextH = (port ? H * 0.42 : H * 0.56) - padY * 2 - progH;
    const px = (n) => n.toFixed(3) + "px";

    // Fit font size cleanly from a reset layout so measurement never depends on a prior frame.
    const base = (port ? 64 : 68) * s;
    const minFs = 24 * s;
    let fs = base;
    this._text.style.height = "auto";
    this._text.style.width = px(tw);
    this._text.style.fontSize = px(fs);
    for (const el of this._tokens) el.style.transform = "none";
    const ulW = Math.max(2, 4 * s);
    for (const h of this._highlights) {
      h.el.style.borderBottom = `${px(ulW)} solid transparent`;
      h.el.style.paddingBottom = px(2 * s);
    }
    let textH = this._text.scrollHeight;
    for (let step = 0; step < 12 && (textH > maxTextH || this._text.scrollWidth > tw + 1) && fs > minFs; step++) {
      fs = Math.max(minFs, fs * 0.88);
      this._text.style.fontSize = px(fs);
      textH = this._text.scrollHeight;
    }
    const ph = Math.min(port ? H * 0.44 : H * 0.62, textH + padY * 2 + progH);
    const top = (port ? H * 0.36 : H * 0.50) - ph / 2;

    let t = 0, plateA = 0, ruleP = 0, progP = 0, textA = 0;
    const show = Boolean(play) && text !== "";
    if (show) {
      t = ms - play.timestamp;
      plateA = ease("inOut", t, 0, BUILD.plate);
      ruleP = ease("out", t, 0, BUILD.rule);
      progP = ease("out", t, BUILD.revealStart, BUILD.reveal);
      textA = ease("out", t, BUILD.revealStart, BUILD.reveal);
    }
    let fade = 1;
    if (stop && show) {
      const u = ms - stop.timestamp;
      fade = 1 - ease("inOut", u, 0, STOP);
      const ex = 1 - ease("exhale", u, 0, STOP);
      plateA = Math.min(plateA, fade);
      textA = Math.min(textA, fade);
      ruleP = Math.min(ruleP, ex);
      progP = Math.min(progP, ex);
    }

    const n = this._tokens.length;
    const tokDur = n <= 1 ? Math.min(208, BUILD.reveal) : Math.max(83, Math.min(180, BUILD.reveal / Math.max(2, n * 0.45)));
    const tokAlpha = new Array(n);
    for (let i = 0; i < n; i++) {
      const start = n <= 1 ? BUILD.revealStart : BUILD.revealStart + (BUILD.reveal - tokDur) * (i / (n - 1));
      const p = show ? ease("out", t, start, tokDur) : 0;
      const a = Math.min(p, fade);
      tokAlpha[i] = a;
      const el = this._tokens[i];
      el.style.opacity = a.toFixed(4);
      el.style.transform = `translateY(${((1 - p) * BUILD.rise * s).toFixed(3)}px)`;
    }
    for (const h of this._highlights) {
      const ha = tokAlpha[h.idx] ?? 0;
      h.el.style.borderBottom = `${px(ulW)} solid ${hexRgba(accent, ha)}`;
    }

    Object.assign(this._plate.style, { left: px(left), top: px(top), width: px(pw), height: px(ph), opacity: plateA });
    Object.assign(this._rule.style, { left: px(left), top: px(top), width: px(ruleW), height: px(ph * ruleP), background: accent, opacity: show && ruleP > 0 ? 1 : 0 });
    Object.assign(this._progress.style, {
      left: px(left), top: px(top + ph - progH), width: px(pw * progP), height: px(progH),
      background: accent, opacity: show && progP > 0 ? 1 : 0,
    });
    Object.assign(this._text.style, {
      left: px(left + ruleW + padX), top: px(top + padY), width: px(tw), height: px(textH),
      opacity: textA > 0 ? 1 : 0,
    });
  }
}
export default GapReveal;
