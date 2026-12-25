// Hermetic tests for ograf-render: a fixture template written here, neutral test colours,
// nothing from Blackmagic. Run: node --test tools/ograf-render/test.mjs
// Skips with a message where Chrome or ffmpeg is missing. The overlay-check case also
// needs numpy and a resolve_workflow.py that has the overlay-check command
// (RESOLVE_WORKFLOW overrides the path).

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, before, describe, it } from "node:test";
import { fileURLToPath } from "node:url";
import { findChrome } from "./find-chrome.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const SCRIPT = join(HERE, "ograf-render.mjs");
const WORKFLOW = process.env.RESOLVE_WORKFLOW || join(HERE, "..", "..", "production", "resolve_workflow.py");

const have = (cmd, args) => spawnSync(cmd, args, { stdio: "ignore" }).status === 0;
const chrome = findChrome();
const skip = !chrome ? "Chrome not found" : !have("ffmpeg", ["-version"]) ? "ffmpeg not found" : false;

// A bar that slides and fades in over 400 ms of play, holds, then fades out from the
// scheduled stopAction. Every value is a pure function of the timestamp.
const graphic = (body) => `
class Fixture extends HTMLElement {
  constructor() {
    super();
    this._schedule = [];
    this._data = {};
    const root = this.attachShadow({ mode: "open" });
    root.innerHTML = '<style>:host{position:absolute;inset:0;display:block}' +
      '.bar{position:absolute;left:40px;top:60px;width:200px;height:50px;border-radius:12px;background:#2a8f5c}' +
      '.t{position:absolute;left:60px;top:70px;color:#f2f2f2;font:bold 24px Helvetica,Arial,sans-serif}</style>' +
      '<div class="bar" data-layer="bar"></div><div class="t" data-layer="title"></div>';
    this._bar = root.querySelector(".bar");
    this._t = root.querySelector(".t");
  }
  async load(p) { this._data = { ...p.data }; this._t.textContent = this._data.title ?? ""; return { statusCode: 200 }; }
  async dispose() { return { statusCode: 200 }; }
  async playAction() { return { statusCode: 200 }; }
  async stopAction() { return { statusCode: 200 }; }
  async customAction() { return { statusCode: 200 }; }
  async updateAction(p) { this._data = { ...this._data, ...p.data }; this._t.textContent = this._data.title ?? ""; return { statusCode: 200 }; }
  async setActionsSchedule(p) { this._schedule = p.schedule; return { statusCode: 200 }; }
  async goToTime(p) {
    const ms = p.timestamp;
    const stop = this._schedule.find((e) => e.action.type === "stopAction")?.timestamp ?? Infinity;
    let a = Math.min(ms / 400, 1);
    if (ms >= stop) a = 1 - Math.min((ms - stop) / 400, 1);
    ${body}
    for (const el of [this._bar, this._t]) { el.style.opacity = String(a); el.style.transform = "translateX(" + (1 - a) * -30 + "px)"; }
    return { statusCode: 200 };
  }
}
export default Fixture;
`;

const manifest = (extra = {}) => ({
  $schema: "https://ograf.ebu.io/v1/specification/json-schemas/graphics/schema.json",
  id: "fixture", name: "Fixture", main: "fixture.js", supportsRealTime: false, supportsNonRealTime: true,
  actionDurations: [{ type: "playAction", duration: 400 }, { type: "stopAction", duration: 400 }],
  schema: { type: "object", properties: { title: { type: "string", default: "TEST" } } },
  v_bmd: { duration: 1.5 }, ...extra,
});

describe("ograf-render", { skip }, () => {
  let work;
  const dirs = {};
  before(() => {
    work = mkdtempSync(join(tmpdir(), "ograf-test-"));
    const make = (name, js, man) => {
      const d = join(work, name);
      mkdirSync(d);
      writeFileSync(join(d, "fixture.js"), js);
      writeFileSync(join(d, "fixture.ograf.json"), JSON.stringify(man));
      dirs[name] = join(d, "fixture.ograf.json");
    };
    make("good", graphic(""), manifest());
    make("random", graphic("a = Math.min(1, Math.max(0, a * (0.9 + Math.random() * 0.1)));"), manifest());
    make("nonrt", graphic(""), manifest({ supportsNonRealTime: false }));
  });
  after(() => rmSync(work, { recursive: true, force: true }));

  const render = (name, out, ...extra) => spawnSync("node", [SCRIPT, dirs[name], "--out", join(work, out), "--size", "320x180", "--keep-frames", ...extra], { encoding: "utf8" });
  const report = (out) => JSON.parse(readFileSync(join(work, out, "report.json"), "utf8"));

  it("renders a ProRes 4444 master that overlay-check passes", (t) => {
    const r = render("good", "a");
    assert.equal(r.status, 0, r.stdout + r.stderr);
    const mov = join(work, "a", "fixture.mov");
    const probe = spawnSync("ffprobe", ["-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name,profile,pix_fmt,color_range,color_space", "-of", "json", mov], { encoding: "utf8" });
    const s = JSON.parse(probe.stdout).streams[0];
    assert.equal(s.codec_name, "prores");
    assert.equal(s.profile, "4444");
    assert.match(s.pix_fmt, /^yuva444p1[02]le$/); // the decoder reports ProRes 4444 as 12-bit
    // ffmpeg 6.1 (CI) writes fewer colour tags into a mov than ffmpeg 8; when a tag is there it must be right.
    if (s.color_range) assert.equal(s.color_range, "tv");
    if (s.color_space) assert.equal(s.color_space, "bt709");
    const help = spawnSync("python3", [WORKFLOW, "overlay-check", "--help"], { encoding: "utf8" });
    if (help.status !== 0 || !have("python3", ["-c", "import numpy"])) return t.skip("overlay-check or numpy not available");
    const o = spawnSync("python3", [WORKFLOW, "overlay-check", mov, "--fps", "24000/1001"], { encoding: "utf8" });
    assert.equal(o.status, 0, o.stdout + o.stderr);
  });

  it("writes boxes for data-layer elements inside the shadow root", () => {
    const b = JSON.parse(readFileSync(join(work, "a", "boxes.json"), "utf8"));
    const layers = b.frames["20"].map((x) => x.layer).sort();
    assert.deepEqual(layers, ["bar", "title"]);
    const bar = b.frames["20"].find((x) => x.layer === "bar");
    assert.equal(Math.round(bar.w), 200);
  });

  it("gives identical per-frame hashes on two runs", () => {
    const r = render("good", "b");
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.deepEqual(report("b").hashes, report("a").hashes);
  });

  it("gives shuffled-order frames equal to sequential ones", () => {
    const r = render("good", "c", "--order", "shuffled", "--no-video");
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.deepEqual(report("c").hashes, report("a").hashes);
  });

  it("fails determinism for a template that calls Math.random() in goToTime", () => {
    const r = render("random", "d", "--no-video");
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.equal(report("d").checks.determinism.pass, false);
  });

  it("waits for a browser whose port file exists before the port is in it", () => {
    const slow = join(work, "slow-chrome");
    writeFileSync(slow, `#!/bin/bash
for a in "$@"; do case "$a" in --user-data-dir=*) : > "\${a#*=}/DevToolsActivePort";; esac; done
sleep 0.5
exec "${chrome}" "$@"
`, { mode: 0o755 });
    const r = render("good", "slow", "--no-video", "--chrome", slow);
    assert.equal(r.status, 0, r.stdout + r.stderr);
  });

  it("gives up on a browser that takes the request and never answers", () => {
    const frozen = join(work, "frozen-chrome");
    writeFileSync(frozen, `#!/usr/bin/env node
const dir = process.argv.find((a) => a.startsWith("--user-data-dir=")).split("=")[1];
require("net").createServer(() => {}).listen(0, "127.0.0.1", function () {
  require("fs").writeFileSync(dir + "/DevToolsActivePort", this.address().port + "\\n/x");
});
`, { mode: 0o755 });
    const r = render("good", "frozen", "--no-video", "--chrome", frozen);
    assert.equal(r.status, 3, r.stdout + r.stderr);
    assert.match(r.stderr, /Chrome opened no page: .*timeout/);
  });

  it("refuses a template without supportsNonRealTime", () => {
    const r = render("nonrt", "e");
    assert.equal(r.status, 2);
    assert.match(r.stderr, /supportsNonRealTime/);
    assert.equal(existsSync(join(work, "e", "fixture.mov")), false);
  });

  it("leaves an earlier render and an unrelated frames folder alone when the new run fails", () => {
    const d = join(work, "broken");
    mkdirSync(d);
    writeFileSync(join(d, "fixture.js"), "throw new Error('import fails');\n");
    writeFileSync(join(d, "fixture.ograf.json"), JSON.stringify(manifest()));
    const out = join(work, "h");
    mkdirSync(join(out, "frames"), { recursive: true });
    writeFileSync(join(out, "fixture.mov"), "previous good render");
    writeFileSync(join(out, "frames", "mine.png"), "not the tool's");
    const r = spawnSync("node", [SCRIPT, join(d, "fixture.ograf.json"), "--out", out, "--size", "320x180", "--keep-frames"], { encoding: "utf8" });
    assert.notEqual(r.status, 0);
    assert.equal(readFileSync(join(out, "fixture.mov"), "utf8"), "previous good render");
    assert.equal(readFileSync(join(out, "frames", "mine.png"), "utf8"), "not the tool's");
    assert.deepEqual(readdirSync(out).sort(), ["fixture.mov", "frames"], "no temp folder or file left behind");
  });

  it("does not replace an existing frames folder when asked to keep frames", () => {
    const out = join(work, "i");
    mkdirSync(join(out, "frames"), { recursive: true });
    writeFileSync(join(out, "frames", "mine.png"), "not the tool's");
    const r = render("good", "i", "--no-video", "--keep-frames");
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.deepEqual(readdirSync(join(out, "frames")), ["mine.png"]);
    assert.equal(readdirSync(out).some((f) => f.startsWith(".frames-")), false);
  });

  it("notes a font wait that timed out in report.json and on stderr, and still renders", () => {
    const d = join(work, "slowfonts");
    mkdirSync(d);
    writeFileSync(join(d, "fixture.js"), graphic("").replace("class Fixture",
      "let n = 0; Object.defineProperty(document.fonts, 'ready', { get: () => (n++ < 20 ? new Promise(() => {}) : Promise.resolve()) });\nclass Fixture"));
    writeFileSync(join(d, "fixture.ograf.json"), JSON.stringify(manifest()));
    const out = join(work, "j");
    const r = spawnSync("node", [SCRIPT, join(d, "fixture.ograf.json"), "--out", out, "--size", "320x180", "--no-video", "--font-wait-ms", "50"],
      { encoding: "utf8" });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stderr, /font\/paint wait timed out/);
    const t = JSON.parse(readFileSync(join(out, "report.json"), "utf8")).font_wait_timeouts;
    assert.equal(t.wait_ms, 50);
    assert.ok(t.frames.length > 0);
  });

  it("flags a font that is not installed", () => {
    assert.equal(report("a").font_wait_timeouts, undefined, "a normal render has no timeout note");
    assert.ok(report("a").fonts.some((f) => f.family === "Helvetica"), "the fixture names Helvetica");
    const d = join(work, "font");
    mkdirSync(d);
    writeFileSync(join(d, "fixture.js"), graphic("").replace("Helvetica,Arial,sans-serif", "ZzNoSuchFace9,sans-serif"));
    writeFileSync(join(d, "fixture.ograf.json"), JSON.stringify(manifest()));
    dirs.font = join(d, "fixture.ograf.json");
    const r = render("font", "f", "--no-video");
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.deepEqual(report("f").checks.fonts.missing, ["ZzNoSuchFace9"]);
    assert.equal(render("font", "g", "--no-video", "--strict-fonts").status, 1);
  });
});
