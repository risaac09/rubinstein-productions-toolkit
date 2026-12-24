"""narrate: lines, timing, candidates, the checks that refuse a render, the text card, the voice retime, and one
real render on generated clips when ffmpeg is on the machine."""
import test_footage as tf  # noqa: F401  first: it sets FOOTAGE_DB and friends before footage_index loads

import json
import re
import os
import shutil
import subprocess

import pytest
from PIL import Image

from footage_index import narrate as N
from footage_index.__main__ import main


def test_parse_lines_reads_rows_and_skips_headings_and_table_rules():
    beats = N.parse_lines("# title\n\n| Line | Brief |\n|---|---|\n| First line. | wide shore |\nSecond | close hands\n")
    assert [(b["beat"], b["line"], b["brief"]) for b in beats] == [(1, "Line", "Brief"), (2, "First line.", "wide shore"), (3, "Second", "close hands")]


@pytest.mark.parametrize("text", ["", "a line with no brief", "line |  "])
def test_parse_lines_refuses_a_row_it_cannot_use(text):
    with pytest.raises(ValueError):
        N.parse_lines(text)


def test_seconds_follow_length_sentence_end_and_last_line():
    assert N.seconds("Short") == 2.6  # the two-second floor and a breath
    assert N.seconds("x" * 65) == 5.6
    assert N.seconds("x" * 64 + ".") == 6.3
    assert N.seconds("x" * 64 + ".", last=True) == 6.8  # the end pause replaces the sentence pause


def test_wrap_leaves_no_word_alone_and_loses_nothing():
    line = "Snow fell all night on a road"
    assert N.textwrap.wrap(line, N.WRAP)[-1] == "road"
    rows = N.wrap(line)
    assert rows == ["Snow fell all", "night on a road"] and " ".join(rows) == line


def _finder(pool):
    def find(c, brief, limit, prefix, max_per_clip, exclude_clips, sources_only=False):
        return [r for r in pool if r["relpath"].startswith(prefix) and r["relpath"] not in exclude_clips][:limit]
    return find


def _row(i, duration=20.0):
    return {"id": i, "relpath": f"Shoots/day/clip{i}.mov", "t": 5.0, "duration": duration, "thumb": None}


def test_candidates_skip_short_clips_and_do_not_offer_a_first_pick_twice():
    beats = N.parse_lines("One line here | wide\nA second line | close\n")
    N.candidates(None, beats, "Shoots/day", k=2, find=_finder([_row(1, 1.0), _row(2), _row(3), _row(4)]))
    assert [p["shot"] for p in beats[0]["candidates"]] == [2, 3]  # clip 1 is too short
    assert [p["shot"] for p in beats[1]["candidates"]] == [3, 4]  # clip 2 is beat 1's
    assert N.check(beats) == []



def test_candidates_offer_what_the_gate_withholds_after_the_passes_marked_and_sequence_prefers_a_pass():
    pool = _finder([_row(i) for i in range(1, 8)])
    why = {1: "soft", 2: "excluded", 3: None, 4: "copy", 5: None, 6: "motion"}  # 7 is outside the gate: never offered
    beats = N.candidates(None, N.parse_lines("One line here | wide\n"), "Shoots/day", k=2, find=pool, reasons=why)
    got = [(p["shot"], p["gated"]) for p in beats[0]["candidates"]]
    assert got == [(3, None), (5, None), (1, "soft"), (4, "copy")]  # passes first, then the failed, the exclude list never
    N.sequence(beats)
    assert beats[0]["pick"] == 0
    strict = N.candidates(None, N.parse_lines("One line here | wide\n"), "Shoots/day", k=2, find=pool, reasons=why, strict=True)
    assert [p["shot"] for p in strict[0]["candidates"]] == [3, 5]  # the old behaviour: passes only
    # a beat with no pass still gets the failed shots, and the pick falls on one of them, marked
    only = N.candidates(None, N.parse_lines("One line here | wide\n"), "Shoots/day", k=2, find=pool, reasons={1: "soft", 6: "dark"})
    assert [(p["shot"], p["gated"]) for p in only[0]["candidates"]] == [(1, "soft"), (6, "dark")]


def test_set_size_moves_rows_and_wrap_together_and_refuses_nonsense(monkeypatch):
    for name in ("FONT_PX", "ROW_PX", "WRAP"):
        monkeypatch.setattr(N, name, getattr(N, name))  # put back after the test
    N.set_size(80)
    assert (N.FONT_PX, N.ROW_PX, N.WRAP) == (80, 103, 19)
    assert len(N.wrap("The boats were pulled up above the line of the tide.")) == 3
    im = N.card("The boats were pulled up above the line of the tide.", 200)
    left, _, right, _ = im.getchannel("A").point(lambda a: 255 if a > 200 else 0).getbbox()
    assert left >= N.SAFE["side"] and right <= N.W - N.SAFE["side"]
    with pytest.raises(ValueError):
        N.set_size(500)


def test_check_names_a_repeat_a_short_clip_a_rushed_line_and_a_missing_shot():
    beats = N.parse_lines("One line here | wide\nA second line | close\nThird | x\nFourth | y\n")
    N.candidates(None, beats, "Shoots/day", find=_finder([_row(1), _row(2), _row(3)]))
    beats[1]["pick"] = 0
    beats[1]["candidates"] = [dict(beats[0]["candidates"][0])]
    beats[2]["candidates"][0]["duration"] = 1.0
    beats[3]["candidates"] = []
    beats[0]["seconds"] = 0.5
    bad = "\n".join(N.check(beats))
    assert "beat 2: the same take as beat 1" in bad and "beat 3: the clip runs 1.0 s" in bad
    assert "beat 4: no shot long enough" in bad and "beat 1: 0.5 s is less than" in bad


def test_chosen_refuses_a_pick_out_of_range():
    beats = N.candidates(None, N.parse_lines("One | wide\n"), "Shoots/day", find=_finder([_row(1)]))
    beats[0]["pick"] = 5
    with pytest.raises(ValueError, match="pick 5"):
        N.check(beats)


def test_card_keeps_text_inside_the_safe_zone_and_darkens_bright_frames():
    assert N.backing(40) == 0 and 0 < N.backing(120) < N.backing(255) == 0.6
    im = N.card("The boats were pulled up above the line of the tide.", 200)
    left, top, right, bottom = im.getchannel("A").point(lambda a: 255 if a > 200 else 0).getbbox()  # the type itself
    assert left >= N.SAFE["side"] and right <= N.W - N.SAFE["side"]
    assert top >= N.SAFE["top"] and bottom <= N.H - N.SAFE["bottom"]
    box = N.text_box(N.wrap("The boats were pulled up above the line of the tide."))
    corner = (box[0] + 60, box[1] + 15)  # inside the patch, clear of the type
    assert im.getpixel(corner)[3] > N.card("The boats were pulled up above the line of the tide.", 40).getpixel(corner)[3] == 0


def test_crop_is_centred_unless_a_pick_places_it():
    assert N.crop({}).endswith("'(iw-ow)*0.5':0") and N.crop({"x": 1}).endswith("'(iw-ow)*1':0")
    for x in (-0.1, 2, "left"):
        with pytest.raises(ValueError):
            N.crop({"x": x})
    band = N.card("The boats were pulled up above the line of the tide.", 255).getchannel("A")
    box = N.text_box(N.wrap("The boats were pulled up above the line of the tide."))
    assert band.getpixel((2, box[1] + 60)) > 100 and band.getpixel((N.W - 3, box[1] + 60)) > 100  # the band reaches both edges
    assert band.getpixel((N.W // 2, box[1] - 220)) == 0  # and is gone well above the text


def test_text_sits_high_centre_or_low_inside_the_safe_zone():
    rows = N.wrap("The boats were pulled up above the line of the tide.")
    high, mid, low = (N.text_box(rows, w) for w in N.PLACES)
    assert high[1] < mid[1] < low[1] and high[1] >= N.SAFE["top"] and low[3] <= N.H - N.SAFE["bottom"]
    alpha = N.card(" ".join(rows), 40, where="low").getchannel("A").point(lambda a: 255 if a > 200 else 0)
    assert alpha.getbbox()[1] > mid[3] - 60 and alpha.getbbox()[3] <= N.H - N.SAFE["bottom"]
    with pytest.raises(ValueError):
        N.text_box(rows, "bottom")


def test_windows_cut_at_the_longest_pauses_and_refuse_too_few():
    speech = [(0.2, 1.0), (1.2, 2.0), (3.0, 4.0), (5.5, 6.0)]  # the 0.2 s gap is inside a line
    assert N.windows(speech, 3, 7.0) == [(0.0, 2.5), (2.5, 4.75), (4.75, 7.0)]
    assert N.speech_spans([(1.0, 1.2), (2.0, 3.0)], 4.0) == [(0.0, 1.0), (1.2, 2.0), (3.0, 4.0)]
    with pytest.raises(ValueError, match="clear pause"):
        N.windows(speech[:2], 3, 7.0)


def test_narrate_command_reports_a_missing_piece_and_a_missing_take(tmp_path):
    with pytest.raises(SystemExit, match="no picks.json"):
        main(["narrate", "render", str(tmp_path)])
    with pytest.raises(SystemExit, match="needs the recording"):
        main(["narrate", "voice", str(tmp_path)])
    with pytest.raises(SystemExit, match="no picks.json"):
        main(["narrate", "manifest", str(tmp_path)])
    with pytest.raises(SystemExit, match="needs --prefix"):
        main(["narrate", "find", str(tmp_path)])


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")
def test_render_and_voice_on_generated_clips(tmp_path):
    def gen(name, src, audio):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"{src}:s=640x360:r=25:d=6", *audio,
                        "-shortest", "-pix_fmt", "yuv420p", str(tmp_path / name)], check=True)
    gen("a.mp4", "testsrc=n=0", ["-f", "lavfi", "-i", "sine=frequency=300:duration=6"])
    gen("b.mp4", "color=c=white", [])  # a silent, bright clip
    piece = tmp_path / "A Piece"
    piece.mkdir()
    beats = N.parse_lines("First line here | x\nThe second and last line. | y\n")
    for b, f in zip(beats, ("a.mp4", "b.mp4")):
        b["candidates"], b["pick"] = [{"shot": 1, "relpath": f, "t": 3.0, "duration": 6.0, "thumb": None}], 0
    (piece / "picks.json").write_text(json.dumps(beats))
    r = N.render(str(piece), resolve=lambda rel: [str(tmp_path / rel)])
    dur, has_a = N._probe(r["file"])
    assert os.path.basename(r["file"]) == "A-Piece_draft1_9x16.mp4" and has_a
    assert abs(dur - (N.seconds(beats[0]["line"]) + N.seconds(beats[1]["line"], last=True))) < 0.3
    assert r["beats"][1]["backing"] == 0.6 > r["beats"][0]["backing"]  # the white clip gets the full patch
    assert Image.open(piece / "check-draft1.jpg").size == (540, 480)
    assert "| 2 |" in (piece / "voice-guide-draft1.md").read_text()
    srt = (piece / "captions-draft1.srt").read_text()
    assert srt.startswith("1\n00:00:00,000 --> 00:00:02,600\nFirst line here\n") and "\n2\n00:00:02,600 --> " in srt

    # a read: tone, a pause, tone. The cut lands in the pause and the take is mixed into the next render.
    take = tmp_path / "take.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5", "-filter_complex", "[1:a]atrim=0:1[s];[0:a][s][2:a]concat=n=3:v=0:a=1", str(take)], check=True)
    beats, bad = N.voice(str(piece), str(take))
    assert bad == [] and abs(beats[0]["seconds"] - 3.0) < 0.15 and abs(beats[1]["seconds"] - 3.0) < 0.15
    r = N.render(str(piece), tag="2", resolve=lambda rel: [str(tmp_path / rel)], music=str(tmp_path / "a.mp4"))
    assert r["voice"] and r["music"] and abs(N._probe(r["file"])[0] - 6.0) < 0.3
    m = N.manifest(str(piece), resolve=lambda rel: [str(tmp_path / rel)], music=str(tmp_path / "a.mp4"))
    assert m["bed"] == str(piece / "bed.wav") and abs(N._probe(m["bed"])[0] - 6.0) < 0.3  # the read and the music, mixed
    assert json.loads((piece / "manifest.json").read_text())["music"]["path"] == m["bed"]


def test_parse_lines_reads_a_relation_a_wordless_shot_and_a_held_shot():
    beats = N.parse_lines("One | wide shore | relay\n- | gulls lifting\nTwo | = | literal: the line names the gull\n")
    assert [(b["line"], b.get("relation"), b.get("hold", False)) for b in beats] == [("One", "relay", False), ("", None, False), ("Two", "literal", True)]
    assert beats[2]["why"] == "the line names the gull" and N.seconds("") == N.SILENT_S
    for text in ("One | wide | pretty", "One | wide | literal", "One | =", "- | wide\n- | ="):
        with pytest.raises(ValueError):
            N.parse_lines(text)


def test_a_held_line_asks_one_clip_for_both_and_check_counts_the_run():
    beats = N.parse_lines("First line here | wide\nA second line held. | =\n")
    assert N.run_s(beats, 0) == 6.4 and N.run_s(beats, 1) == 3.8  # the held line is the last, so it takes the end pause
    N.candidates(None, beats, "Shoots/day", find=_finder([_row(1, 4.0), _row(2, 7.0)]))
    assert [p["shot"] for p in beats[0]["candidates"]] == [2] and beats[1]["candidates"] == []
    assert N.check(beats) == []
    beats[0]["candidates"][0]["duration"] = 4.0
    assert "the line needs 6.4 s" in N.check(beats)[0]


def test_sequence_varies_scale_avoids_twins_and_used_takes_and_opens_wide():
    import numpy as np

    def beat(n, *cands):
        return {"beat": n, "line": "x", "brief": "y", "pick": 0,
                "candidates": [{"shot": s, "relpath": f"c{s}.mov", "scale": sc, "t": 1.0, "duration": 9.0, "thumb": None} for s, sc in cands]}
    beats = [beat(1, (1, "close"), (2, "wide")), beat(2, (3, "wide"), (4, "medium")), beat(3, (4, "medium"), (5, "close")), beat(4, (6, "wide"), (7, "wide"))]
    e = lambda *v: np.array(v, np.float32)
    N.sequence(beats, {5: e(1, 0), 6: e(1, 0), 7: e(0, 1)})
    # opens on the wide; then not wide again; then not the take beat 2 used; then not the twin of shot 5
    assert [N.chosen(b)["shot"] for b in beats] == [2, 4, 5, 7]
    assert [b["pick"] for b in N.sequence([beat(1, (1, None), (2, None))])] == [0]  # nothing known: the search's order stands


def test_check_refuses_a_hold_with_nothing_before_it():
    assert N.check([{"beat": 1, "line": "x", "brief": "=", "hold": True, "candidates": []}]) == ["beat 1: there is no shot before it to hold"]


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")
def test_voice_splices_a_wordless_shot_into_the_read(tmp_path):
    beats = N.parse_lines("First line here | x\n- | y\nThe second and last line. | z\n- | w\n")
    for b in beats:
        b["candidates"], b["pick"] = [{"shot": b["beat"], "relpath": f"{b['beat']}.mp4", "t": 4.5, "duration": 9.0, "thumb": None}], 0
    (tmp_path / "picks.json").write_text(json.dumps(beats))
    take = tmp_path / "take.wav"  # tone 2.5 s, pause 1 s, tone 2.5 s
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5", "-filter_complex", "[1:a]atrim=0:1[s];[0:a][s][2:a]concat=n=3:v=0:a=1", str(take)], check=True)
    beats, bad = N.voice(str(tmp_path), str(take))
    assert bad == [] and [b.get("seconds") for b in beats] == [3.0, None, 3.0, None]
    assert beats[0]["voice"] == str(tmp_path / "voice.wav") and abs(N._probe(beats[0]["voice"])[0] - (6.0 + 2 * N.SILENT_S)) < 0.1
    quiet = subprocess.run(["ffmpeg", "-hide_banner", "-i", beats[0]["voice"], "-af", "silencedetect=noise=-35dB:d=2.9", "-f", "null", "-"], capture_output=True, text=True).stderr
    # each silent shot sits where its beat does: the first joins the half pauses either side of it (2.5 to 6.5 s)
    assert [round(float(x), 1) for x in re.findall(r"silence_start: ([\d.]+)", quiet)] == [2.5, 9.0]


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")
def test_held_and_wordless_beats_render_and_make_a_manifest(tmp_path):
    for name, src in (("a.mp4", "testsrc=n=0"), ("b.mp4", "color=c=white")):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"{src}:s=640x360:r=25:d=9", "-pix_fmt", "yuv420p", str(tmp_path / name)], check=True)
    piece = tmp_path / "piece"
    piece.mkdir()
    beats = N.parse_lines("First line here | x\nA second line held. | =\n- | y\n")
    for b, f in ((beats[0], "a.mp4"), (beats[2], "b.mp4")):
        b["candidates"], b["pick"] = [{"shot": 1, "relpath": f, "t": 4.5, "duration": 9.0, "thumb": None}], 0
    beats[1]["candidates"] = []
    (piece / "picks.json").write_text(json.dumps(beats))
    where = lambda rel: [str(tmp_path / rel)]
    r = N.render(str(piece), resolve=where)
    assert abs(N._probe(r["file"])[0] - (2.6 + 3.3 + 3.0)) < 0.3
    assert [g["file"] for g in r["beats"]] == ["a.mp4", "a.mp4", "b.mp4"]
    assert r["beats"][0]["blurred"] and r["beats"][0]["backing"] >= 0.25  # the test card is busy under the text
    assert not r["beats"][2]["blurred"] and r["beats"][2]["backing"] == 0  # no words, nothing behind them
    assert (piece / "captions-draft1.srt").read_text().count(" --> ") == 2
    assert [g["text"] for g in r["beats"]] == ["centre", "centre", None]
    beats[0]["text"] = "low"
    (piece / "picks.json").write_text(json.dumps(beats))
    placed = N.render(str(piece), tag="p", resolve=where, place=True)
    assert placed["beats"][0]["text"] == "low" and placed["beats"][1]["text"] in N.PLACES  # a stated place wins; the rest are measured

    m = N.manifest(str(piece), resolve=where)
    doc = json.loads((piece / "manifest.json").read_text())
    one, two, three = doc["clips"][0]["spans"]
    assert m["spans"] == 3 and one["source"] == two["source"] != three["source"] and two["in"] == one["out"]
    assert abs(sum(s["out"] - s["in"] for s in doc["clips"][0]["spans"]) - r["seconds"]) < 0.05 and "music" not in doc and doc["camera_sound"] is True
    assert (piece / "captions.srt").read_text().count(" --> ") == 2
    cmd_assemble = pytest.importorskip("rpresolve.cmd_assemble")
    plan = cmd_assemble.plan(doc)
    assert m["validated"] and [s["continues"] for s in plan["spans"]] == [False, True, False]


def test_align_windows_splits_on_exact_word_boundaries_despite_midline_pause():
    words = [
        {"word": "Snow", "start": 0.2, "end": 0.5},
        {"word": "fell", "start": 1.4, "end": 1.7},  # 0.9s dramatic pause inside line 1
        {"word": "quietly.", "start": 1.8, "end": 2.2},
        {"word": "Morning", "start": 2.8, "end": 3.2},
        {"word": "light.", "start": 3.3, "end": 3.7},
    ]
    spans = N.align_windows(["Snow fell quietly.", "Morning light."], words, 4.5)
    assert spans == [(0.0, 2.5), (2.5, 4.5)]


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")
def test_narrate_16x9_render_and_overlay_manifest(tmp_path):
    for name, src in (("a.mp4", "testsrc=n=0"), ("b.mp4", "color=c=black")):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"{src}:s=640x360:r=25:d=8",
                        "-pix_fmt", "yuv420p", str(tmp_path / name)], check=True)
    piece = tmp_path / "winter"
    piece.mkdir()
    beats = N.parse_lines("First winter line. | wide\nSecond line. | close\n")
    beats[0]["candidates"], beats[0]["pick"] = [{"shot": 1, "relpath": "a.mp4", "t": 4.0, "duration": 8.0, "thumb": None, "x": 0.3}], 0
    beats[1]["candidates"], beats[1]["pick"] = [{"shot": 2, "relpath": "b.mp4", "t": 4.0, "duration": 8.0, "thumb": None, "x": 0.7}], 0
    (piece / "picks.json").write_text(json.dumps(beats))
    where = lambda rel: [str(tmp_path / rel)]
    r16 = N.render(str(piece), tag="1", resolve=where, aspect="16x9")
    assert os.path.basename(r16["file"]) == "winter_draft1_16x9.mp4"
    assert r16["size"] == [1920, 1080]
    assert Image.open(piece / "check-draft1.jpg").size == (960, 270)
    m16 = N.manifest(str(piece), resolve=where, aspect="16x9", overlays=True)
    assert os.path.basename(m16["file"]) == "manifest-16x9.json"
    assert m16["overlays"] == 2
    doc16 = json.loads((piece / "manifest-16x9.json").read_text())
    assert len(doc16["overlays"]) == 2 and all(os.path.isfile(o["path"]) for o in doc16["overlays"])
    m9 = N.manifest(str(piece), resolve=where, aspect="9x16", overlays=True)
    assert m9["crops"] and os.path.isfile(m9["crops"])
    crops = json.loads(open(m9["crops"]).read())
    assert [it["cx"] for it in crops["items"]] == [0.3, 0.7]
