"""
qc: one FAIL-first QC table for a rendered file: deliver-check's rows (with
--dest) plus ffmpeg blackdetect, freezedetect, scdet, ebur128, astats and
silencedetect (portrait renders add hook WARN rows that never change the exit).
Sound rows (VP-121, all thresholds working defaults, see qc.py): lra, phone_proxy,
and with cut times (a start column in --shots, else the file's own scdet cuts)
true_peak_per_cut and silence_at_cut; speech_vs_rest with --words; stems_sum with
--stems. WARN rows do not fail the table.
Offline rows (VP-23a, VP-20, working defaults, see qc.py): blackdetect warns on
leading black under 2 s (a fade-in; other black stays FAIL), social_fps warns
under 30 fps on a social destination, sha256 is reported (--sha256 HEX asserts
it), safe_zone warns on persistent edges in the 9:16 margins. Opt-in rows (VP-20):
sync (--sync-ref), colour (--colour) and stabiliser (--stabiliser); see qc.py. Their thresholds
were calibrated on 2026-11-14 against 39 renders and proxies: sync offset is gate-ready, sync
drift, colour and stabiliser are advisory. A failed read in colour or stabiliser is a WARN row.
Picture rows (--picture): gamut, noise and flicker, WARN-only, every threshold an
uncalibrated working default (see qc.py); they leave the colour row's read alone.
File rows, always on (see qc.py): frame_count counts the frames in the file (against
--frames N, else against its own duration x frame rate), decode decodes one at the
start and the middle and the last ones to the end, and complete holds a QuickTime or MP4
file to the sizes its own boxes state, so one cut short fails (an .mkv or .ts cut between
two frames needs --frames); fresh (--started WHEN) fails a file older than the render
that should have written it.
"""

import json
import sys

from rpresolve import cli

NAME = "qc"
HELP = "Offline: one FAIL-first QC table for a rendered file"


def add_arguments(p):
    p.add_argument("file")
    p.add_argument("--dest", help="Destination key from resolve-config.json; adds "
                   "deliver-check's rows and the loudness target. A social one (social_9x16) also "
                   "adds social_fps (WARN under 30 fps) and safe_zone (WARN on burned-in edges in "
                   "the 9:16 margins)")
    p.add_argument("--config", dest="deliver_config",
                   help="A config overlay kept outside this repo (may also go before the command)")
    p.add_argument("--fps", help="The timeline's frame rate to assert (with --dest)")
    p.add_argument("--size", help="WIDTHxHEIGHT to assert for a timeline-size destination")
    p.add_argument("--duration", type=float, metavar="SECONDS",
                   help="Expected duration (the lock); adds a duration row")
    p.add_argument("--shots", metavar="CSV",
                   help="Shot list: a header row, then one row per shot; the cut count is checked "
                   "against rows minus one")
    p.add_argument("--words", metavar="JSON",
                   help="mlx_whisper word-level JSON of this file: adds speech_vs_rest (speech "
                   "loudness against the rest; WARN when the rest is within 6 LU of speech or "
                   "louder, a working default)")
    p.add_argument("--stems", nargs="+", metavar="WAV",
                   help="Stem files: adds stems_sum (stems summed against the mix: integrated "
                   "within 0.1 LU and residual under -50 dBFS, working defaults). Takes every "
                   "path after it, so give it last")
    p.add_argument("--sha256", metavar="HEX",
                   help="Expected sha256 of the file: adds a FAIL when it differs (the row "
                   "always reports the hash)")
    p.add_argument("--sync-ref", metavar="FILE",
                   help="The recording this file's sound came from: adds sync (offset and drift "
                   "against it over several windows; offset FAIL over one frame at the file's "
                   "rate, WARN over half; drift is advisory)")
    p.add_argument("--colour", action="store_true",
                   help="Adds colour (advisory): every frame at 1.5 a second, bars masked; FAIL over 0.1 "
                   "percent of the picture at hard clipping (Y 252 and up or 4 and under), WARN over "
                   "1 percent above Y 235; the low side is reported, not warned")
    p.add_argument("--stabiliser", action="store_true",
                   help="Adds stabiliser (advisory, never a gate): the worst of 12 bursts' frame-to-frame "
                   "shake of the render, to a fraction of a pixel (WARN over 0.3 px of 320); judges "
                   "the picture, not the stabiliser's settings")
    p.add_argument("--picture", action="store_true",
                   help="Adds gamut (share of the picture outside Rec.709, with chroma percentiles), noise "
                   "(in flat areas) and flicker (frame-to-frame mean luma): WARN-only, advisory, every "
                   "threshold an uncalibrated working default")
    p.add_argument("--frames", type=int, metavar="N",
                   help="The frame count the edit says the file holds: frame_count must equal it "
                   "(without it the file is held to its own duration x frame rate)")
    p.add_argument("--started", metavar="WHEN",
                   help="When the render was started, epoch seconds or ISO 8601 (local time unless "
                   "it carries an offset): adds fresh, FAIL when the file was last written before it")
    p.add_argument("--set", action="append", metavar="KEY=VALUE",
                   help="Override a threshold (repeatable); keys are in rpresolve/qc.py THRESHOLDS")
    p.add_argument("--json", action="store_true", help="Print the result as JSON")


def run(args):
    """The QC table: deliver-check's rows (with --dest) plus the ffmpeg
    rows. Exit 0 all pass, 1 any fail (or an unreadable file), 2 ffprobe or
    ffmpeg missing."""
    from rpresolve import deliver, delivercheck as dc, qc
    try:
        th = qc.parse_overrides(args.set)
        if (args.fps or args.size) and not args.dest:
            raise ValueError("--fps and --size assert against a destination: add --dest.")
        dest = folders = None
        if args.dest:
            config = cli.deliver_config(args)
            dest, folders = deliver.destination(config, args.dest), deliver.subfolders(config)
        size = cli.size(args.size) if args.size else None
        if args.fps:
            dc.parse_fps(args.fps)
        r = qc.run(args.file, dest, config_folders=folders, fps=args.fps, size=size,
                   expected_duration=args.duration,
                   shots=qc.shot_count(args.shots) if args.shots else None, thresholds=th,
                   shot_cut_times=qc.shot_cuts(args.shots) if args.shots else None,
                   words=qc.load_words(args.words) if args.words else None,
                   stems=args.stems, sha256=args.sha256, sync_ref=args.sync_ref,
                   colour=args.colour, stabiliser=args.stabiliser, picture=args.picture,
                   expected_frames=args.frames,
                   started=qc.parse_when(args.started) if args.started else None)
    except dc.ToolMissing as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    except (dc.CheckError, deliver.DeliverError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(r, indent=1, default=str))
    else:
        sys.stdout.write(qc.format_report(r))
    return 0 if r["status"] == "pass" else 1


if __name__ == "__main__":
    cli.script(__name__)
