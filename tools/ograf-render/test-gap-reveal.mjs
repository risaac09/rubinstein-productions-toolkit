// Tests for the gap reveal template: lint, motion spec, a ProRes 4444 render per data set
// (word mode, char mode, no highlight) and shape (9:16 and 16:9), then checks on alpha,
// length, progressive reveal, highlighted keyword, easing, safe-zone margins, contrast and
// determinism, read from the decoded master and from boxes.json.
// Run: node --test tools/ograf-render/test-gap-reveal.mjs
// Skips with a message where Chrome or ffmpeg is missing; the python cases need python3.

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, before, describe, it } from "node:test";
import { fileURLToPath } from "node:url";
import { findChrome } from "./find-chrome.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const DIR = join(HERE, "templates", "gap-reveal");
const MANIFEST = join(DIR, "gap-reveal.ograf.json");
const SCRIPT = join(HERE, "ograf-render.mjs");
const PRODUCTION = join(HERE, "..", "..", "production");

const have = (cmd, args) => spawnSync(cmd, args, { stdio: "ignore" }).status === 0;
const chrome = findChrome();
const skip = !chrome ? "Chrome not found" : !have("ffmpeg", ["-version"]) ? "ffmpeg not found" : false;
const py = (code) => spawnSync("python3", ["-c", code], { cwd: PRODUCTION, encoding: "utf8", env: { ...process.env, PYTHONPATH: PRODUCTION } });

const spec = JSON.parse(readFileSync(join(DIR, "motion.json"), "utf8"));
const FRAME_MS = 1001 / 24;
const INK = [0x1a, 0x14, 0x12];

const DATA = {
  wordMode: {},
  charMode: { text: "SAY WHY BEFORE YOU CUT", highlight: "WHY", mode: "char" },
  plain: { text: "NO HIGHLIGHT KEYWORD HERE", highlight: "", mode: "word" },
};
// [data set, width, height]. 480x270 is 16:9, 360x640 is 9:16.
const RUNS = [
  ["wordMode", 480, 270], ["charMode", 480, 270], ["plain", 480, 270],
  ["wordMode", 360, 640], ["charMode", 360, 640],
];

// CSS cubic-bezier, solved by bisection (the same maths as the template, written separately).
function bezier([x1, y1, x2, y2], x) {
  if (x <= 0) return 0;
  if (x >= 1) return 1;
  const at = (a, b, s) => 3 * a * s * (1 - s) ** 2 + 3 * b * s * s * (1 - s) + s ** 3;
  let lo = 0, hi = 1;
  for (let i = 0; i < 60; i++) { const m = (lo + hi) / 2; if (at(x1, x2, m) < x) lo = m; else hi = m; }
  return at(y1, y2, (lo + hi) / 2);
}
const lum = ([r, g, b]) => [r, g, b].map((v) => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; })
  .reduce((a, v, i) => a + v * [0.2126, 0.7152, 0.0722][i], 0);
const contrast = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };

describe("Gap reveal", () => {
  it("passes motionlint, and the template's curves and timings match the spec", (t) => {
    const js = readFileSync(join(DIR, "gap-reveal.js"), "utf8");
    const curves = JSON.parse(js.match(/const CURVES = (\{.*\});/)[1].replace(/(\w+):/g, '"$1":'));
    assert.deepEqual(curves, spec.curves);
    const B = JSON.parse(js.match(/const BUILD = (\{.*\});/)[1].replace(/(\w+):/g, '"$1":'));
    const tw = (i) => spec.segments[0].tweens[i];
    const close = (ms, frames, what) => assert.ok(Math.abs(ms - frames * FRAME_MS) <= FRAME_MS, `${what}: ${ms} ms vs ${frames} frames`);
    close(B.plate, tw(0).frames, "plate");
    close(B.rule, tw(1).frames, "rule");
    close(B.revealStart, tw(2).start, "reveal start");
    close(B.reveal, tw(2).frames, "reveal");
    close(Number(js.match(/const STOP = (\d+)/)[1]), spec.segments[2].tweens[0].frames, "stop");
    assert.doesNotMatch(js, /Math\.random|setTimeout|setInterval|requestAnimationFrame|new Date|\.animate\(/);
    const r = spawnSync("python3", ["-m", "rpresolve.motionlint", join(DIR, "motion.json")], { cwd: PRODUCTION, encoding: "utf8" });
    if (r.error) return t.skip("python3 not available");
    assert.equal(r.status, 0, r.stdout + r.stderr);
  });

  it("declares a manifest Resolve accepts", () => {
    const m = JSON.parse(readFileSync(MANIFEST, "utf8"));
    assert.equal(m.id, "gap-reveal");
    assert.equal(m.supportsNonRealTime, true);
    assert.deepEqual(Object.keys(m.schema.properties), ["text", "highlight", "mode", "accentColor"]);
    for (const p of Object.values(m.schema.properties)) assert.ok(p.title && "default" in p);
    assert.deepEqual(m.schema.properties.mode.enum, ["word", "char"]);
    const play = m.actionDurations.find((d) => d.type === "playAction").duration;
    assert.ok(Math.abs(play - spec.segments[0].frames * FRAME_MS) < FRAME_MS, "play length matches build");
    assert.equal(Math.round(m.v_bmd.duration * 24000 / 1001), spec.length);
    const lint = process.env.OGRAF_LINT || "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/OGraf HTML Templates/Scripts/lint-ograf.py";
    if (existsSync(lint)) {
      const r = spawnSync("python3", [lint, DIR], { encoding: "utf8" });
      assert.equal(r.status, 0, r.stdout + r.stderr);
      assert.match(r.stdout, /0 error\(s\), 0 warning\(s\)/);
    }
  });

  describe("renders", { skip }, () => {
    let work, margins;
    const out = new Map();
    before(() => {
      const r = py("import json; from rpresolve import safezone as z; print(json.dumps({'tall': z.margins(1080, 1920), 'wide': z.margins(1920, 1080)}))");
      assert.equal(r.status, 0, "rpresolve.safezone must import: " + r.stderr);
      margins = JSON.parse(r.stdout);
      work = mkdtempSync(join(tmpdir(), "gap-reveal-"));
      for (const [set, w, h] of RUNS) {
        const dir = join(work, `${set}-${w}x${h}`);
        const res = spawnSync("node", [SCRIPT, MANIFEST, "--out", dir, "--size", `${w}x${h}`, "--data", JSON.stringify(DATA[set])], { encoding: "utf8" });
        assert.equal(res.status, 0, `${set} ${w}x${h}: ${res.stdout}${res.stderr}`);
        const boxes = JSON.parse(readFileSync(join(dir, "boxes.json"), "utf8")).frames;
        const raw = spawnSync("ffmpeg", ["-v", "error", "-i", join(dir, "gap-reveal.mov"),
          "-vf", "scale=in_range=tv:in_color_matrix=bt709:out_range=pc,format=rgba", "-f", "rawvideo", "-"], { maxBuffer: 1 << 29 });
        assert.equal(raw.status, 0, String(raw.stderr));
        out.set(`${set}-${w}x${h}`, { set, w, h, dir, boxes, raw: raw.stdout, frames: raw.stdout.length / (w * h * 4) });
      }
    });
    after(() => work && rmSync(work, { recursive: true, force: true }));

    const each = (fn) => () => { for (const run of out.values()) fn(run); };
    const px = (run, f, x, y) => { const o = ((f * run.h + y) * run.w + x) * 4; return [...run.raw.subarray(o, o + 4)]; };
    const layer = (run, f, name) => run.boxes[f].find((l) => l.layer === name);
    const bbox = (run, f) => {
      let x0 = run.w, y0 = run.h, x1 = -1, y1 = -1;
      for (let y = 0; y < run.h; y++) for (let x = 0; x < run.w; x++) {
        if (run.raw[((f * run.h + y) * run.w + x) * 4 + 3] > 0) { x0 = Math.min(x0, x); x1 = Math.max(x1, x); y0 = Math.min(y0, y); y1 = Math.max(y1, y); }
      }
      return x1 < 0 ? null : { x0, y0, x1, y1 };
    };
    const brightCount = (run, f) => {
      const tx = layer(run, f, "text");
      let n = 0;
      for (let y = Math.round(tx.y); y < Math.round(tx.y + tx.h); y++) {
        for (let x = Math.round(tx.x); x < Math.round(tx.x + tx.w); x++) {
          if (lum(px(run, f, x, y)) > 0.35) n++;
        }
      }
      return n;
    };

    it("is ProRes 4444 with alpha and the spec's length", each((run) => {
      const p = JSON.parse(spawnSync("ffprobe", ["-v", "error", "-select_streams", "v:0", "-count_frames", "-show_entries", "stream=codec_name,profile,pix_fmt,nb_read_frames,width,height", "-of", "json", join(run.dir, "gap-reveal.mov")], { encoding: "utf8" }).stdout).streams[0];
      assert.equal(p.codec_name, "prores");
      assert.equal(p.profile, "4444");
      assert.match(p.pix_fmt, /^yuva444p1[02]le$/);
      assert.equal(Number(p.nb_read_frames), spec.length);
      assert.equal(run.frames, spec.length);
      assert.deepEqual([p.width, p.height], [run.w, run.h]);
    }));

    it("is fully clear on the first and last frame, and opaque on the hold", each((run) => {
      assert.equal(bbox(run, 0), null, "first frame");
      assert.equal(bbox(run, spec.length - 1), null, "last frame");
      const hold = spec.cues.hold + 2;
      assert.equal(px(run, hold, 0, 0)[3], 0, "corner stays clear");
      assert.equal(layer(run, hold, "plate").opacity, 1, "plate opaque on hold");
    }));

    it("reveals text progressively across build frames in both word and char modes", each((run) => {
      const early = brightCount(run, 6);
      const mid = brightCount(run, 14);
      const full = brightCount(run, spec.cues.hold + 2);
      assert.ok(full > mid && mid > early, `${run.set} ${run.w}x${run.h}: bright pixels should grow (${early} < ${mid} < ${full})`);
      const progMid = layer(run, 12, "progress").w;
      const progFull = layer(run, spec.cues.hold + 2, "progress").w;
      assert.ok(progMid > 0 && progMid < progFull, "progress bar advances during reveal");
    }));

    it("marks the highlighted keyword when configured and omits it when blank", () => {
      const hold = spec.cues.hold + 2;
      for (const key of ["wordMode-480x270", "charMode-480x270", "wordMode-360x640", "charMode-360x640"]) {
        const hl = layer(out.get(key), hold, "highlight");
        assert.ok(hl && hl.w > 4 && hl.h > 4, `highlight present in ${key}`);
      }
      assert.equal(layer(out.get("plain-480x270"), hold, "highlight"), undefined, "no highlight when blank");
    });

    it("eases plate and rule on the spec's curves with no overshoot", each((run) => {
      const end = layer(run, spec.cues.hold + 2, "rule").h;
      const t = (f) => f * FRAME_MS;
      const stopAt = Math.floor((4000 - 416) / FRAME_MS + 1e-9) * FRAME_MS;
      const near = (got, want, what, f) => assert.ok(Math.abs(got - want) < 0.02, `${what} frame ${f}: ${got} vs ${want}`);
      for (let f = 0; f < spec.length; f++) {
        const u = t(f) - stopAt;
        const fade = u < 0 ? 1 : 1 - bezier(spec.curves.inOut, u / 416);
        near(layer(run, f, "plate").opacity, Math.min(bezier(spec.curves.inOut, t(f) / 167), fade), "plate", f);
        near(layer(run, f, "rule").h / end, Math.min(bezier(spec.curves.out, t(f) / 250), u < 0 ? 1 : 1 - bezier(spec.curves.exhale, u / 416)), "rule", f);
        for (const l of run.boxes[f]) assert.ok(l.opacity >= 0 && l.opacity <= 1, "no overshoot");
      }
    }));

    it("keeps every opaque pixel inside safe-zone margins across 16:9 and 9:16", each((run) => {
      const [top, bottom, side] = run.h >= 1.5 * run.w ? margins.tall : margins.wide;
      let seen = 0;
      for (let f = 0; f < spec.length; f += 2) {
        const b = bbox(run, f);
        if (!b) continue;
        seen++;
        assert.ok(b.x0 >= run.w * side - 1 && b.x1 <= run.w * (1 - side) + 1, `${run.set} ${run.w}x${run.h} f${f} x ${b.x0}-${b.x1}`);
        assert.ok(b.y0 >= run.h * top - 1 && b.y1 <= run.h * (1 - bottom) + 1, `${run.set} ${run.w}x${run.h} f${f} y ${b.y0}-${b.y1}`);
      }
      assert.ok(seen > 30, "reveal visible for most of clip");
    }));

    it("keeps text readable at 7:1 over light and dark backgrounds", each((run) => {
      const f = spec.cues.hold + 4;
      const plate = layer(run, f, "plate");
      const x0 = Math.round(plate.x), y0 = Math.round(plate.y), x1 = Math.round(plate.x + plate.w), y1 = Math.round(plate.y + plate.h);
      const base = px(run, f, x1 - 4, Math.round((y0 + y1) / 2));
      INK.forEach((v, i) => assert.ok(Math.abs(base[i] - v) <= 6, `plate colour ${base}`));
      let bright = base;
      for (let y = y0; y < y1 - 4; y++) for (let x = x0 + 12; x < x1 - 4; x++) {
        const p = px(run, f, x, y);
        if (lum(p) > lum(bright)) bright = p;
      }
      for (const bg of [[242, 242, 242], [16, 16, 16]]) {
        const over = (p) => p.slice(0, 3).map((c, i) => (p[3] * c + (255 - p[3]) * bg[i]) / 255);
        assert.ok(contrast(over(bright), over(base)) >= 7, `contrast over ${bg[0]}: ${contrast(over(bright), over(base))}`);
      }
    }));

    it("renders the same pixels on a second run", () => {
      const run = out.get("charMode-360x640");
      const r = spawnSync("node", [SCRIPT, MANIFEST, "--out", join(work, "again"), "--size", "360x640", "--data", JSON.stringify(DATA.charMode), "--no-video"], { encoding: "utf8" });
      assert.equal(r.status, 0, r.stdout + r.stderr);
      assert.deepEqual(JSON.parse(readFileSync(join(work, "again", "report.json"), "utf8")).hashes, JSON.parse(readFileSync(join(run.dir, "report.json"), "utf8")).hashes);
    });
  });
});
