// Beat word. Every pixel is a pure function of the goToTime timestamp and the action
// schedule; the timings and curves below match motion.json. No timers, no randomness,
// no animation objects. Scales cleanly with no overshoot on beat cuts across 16:9, 9:16 and 1:1.

const CURVES = { out: [0.16, 1, 0.3, 1], exhale: [0.45, 0, 0.2, 1], inOut: [0.65, 0, 0.35, 1] };
const BUILD = { plate: 125, rule: 166, word: 166, scaleFrom: 0.78 };
const STOP = 166;
const STOP_SCALE = 0.94;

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

class BeatWord extends HTMLElement {
  constructor() {
    super();
    this._schedule = [];
    this._state = { word: "NOW", accentColor: "#c8923a", showPlate: true };
    this._ms = 0;
    const root = this.attachShadow({ mode: "open" });
    root.innerHTML = `<style>
      :host{position:absolute;inset:0;display:block;overflow:hidden}
      .plate{position:absolute;background:#1a1412}
      .rule{position:absolute;background:#c8923a}
      .word,.m{font-family:'EB Garamond','Source Serif 4',Georgia,serif;font-weight:700;text-transform:uppercase;letter-spacing:.04em;white-space:nowrap}
      .word{position:absolute;text-align:center;color:#faf8f5;transform-origin:50% 50%;overflow:hidden}
      .m{position:absolute;visibility:hidden}
    </style>
    <div class="plate" data-layer="plate"></div><div class="rule" data-layer="rule"></div>
    <div class="word" data-layer="word"></div><span class="m"></span>`;
    for (const k of ["plate", "rule", "word", "m"]) this["_" + k] = root.querySelector("." + k);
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

  _setFrame(ms, schedule = this._schedule) {
    this._ms = ms;
    const due = schedule.filter((e) => e.timestamp <= ms);
    const data = { ...this._state };
    for (const e of due) if (e.action.type === "updateAction") Object.assign(data, e.action.params?.data);
    const play = due.filter((e) => e.action.type === "playAction").pop();
    const stop = play && due.find((e) => e.action.type === "stopAction" && e.timestamp > play.timestamp);

    const W = this.clientWidth || window.innerWidth, H = this.clientHeight || window.innerHeight;
    const port = H > W;
    const s = port ? W / 1080 : H / 1080;
    const text = esc(data.word).trim();
    const showPlate = data.showPlate !== false;
    const accent = esc(data.accentColor) || "#c8923a";

    // Fit word cleanly inside 84% frame width (8% side margins clear 6% portrait and 5% landscape safe zones).
    const maxPw = port ? W * 0.84 : Math.min(W * 0.84, 1360 * s);
    const padX = 48 * s, padY = 28 * s, ruleH = 8 * s;
    const maxTw = maxPw - padX * 2;
    const room = maxTw * 0.96;
    const base = (port ? 128 : 144) * s;

    this._m.style.fontSize = base + "px";
    this._m.textContent = text;
    const measured = this._m.getBoundingClientRect().width;
    const fit = measured > room && measured > 0 ? base * room / measured : base;
    const drawnW = measured > room && measured > 0 ? room : measured;
    const lh = fit * 1.16;
    const pw = Math.min(maxPw, Math.max(drawnW + padX * 2, 220 * s));
    const ph = lh + padY * 2 + ruleH;
    const left = (W - pw) / 2;
    // Portrait sits centred in the [14%, 65%] safe band; landscape and square sit dead centre.
    const top = (port ? H * 0.40 : H * 0.50) - ph / 2;

    let plateA = 0, wordA = 0, ruleP = 0, scale = BUILD.scaleFrom;
    const show = Boolean(play) && text !== "";
    if (show) {
      const t = ms - play.timestamp;
      plateA = ease("inOut", t, 0, BUILD.plate);
      ruleP = ease("out", t, 0, BUILD.rule);
      const wp = ease("out", t, 0, BUILD.word);
      wordA = wp;
      scale = BUILD.scaleFrom + (1 - BUILD.scaleFrom) * wp;
    }
    if (stop && show) {
      const u = ms - stop.timestamp;
      const fade = 1 - ease("inOut", u, 0, STOP);
      const ex = ease("exhale", u, 0, STOP);
      plateA = Math.min(plateA, fade);
      wordA = Math.min(wordA, fade);
      ruleP = Math.min(ruleP, 1 - ex);
      scale = Math.min(scale, 1 - (1 - STOP_SCALE) * ex);
    }

    const px = (n) => n.toFixed(3) + "px";
    if (showPlate) {
      Object.assign(this._plate.style, {
        display: "block", left: px(left), top: px(top), width: px(pw), height: px(ph), opacity: plateA,
      });
    } else {
      this._plate.style.display = "none";
    }
    const rw = pw * ruleP;
    Object.assign(this._rule.style, {
      left: px(left + (pw - rw) / 2), top: px(top + ph - ruleH), width: px(rw), height: px(ruleH),
      background: accent, opacity: show && ruleP > 0 ? 1 : 0,
    });
    this._word.textContent = text;
    Object.assign(this._word.style, {
      display: text ? "block" : "none",
      left: px(left + padX), top: px(top + padY), width: px(pw - padX * 2), height: px(lh),
      lineHeight: px(lh), fontSize: px(fit), opacity: wordA,
      transform: `scale(${scale.toFixed(4)})`,
      textShadow: showPlate ? "none" : `0 ${px(2 * s)} ${px(12 * s)} rgba(0,0,0,0.75)`,
    });
  }
}
export default BeatWord;
