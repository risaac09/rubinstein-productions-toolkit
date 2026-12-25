# transcribe

**Status:** operational.

`python3 -m rpresolve.transcribe MEDIA --backend NAME` turns speech into the
Whisper-shaped JSON the rest of `rpresolve` already reads. Run it from
`production/`. Offline and stdlib only; a backend brings its own engine.

| Backend | Where | Needs | State |
|---|---|---|---|
| `mlx-whisper` | Apple silicon | `mlx_whisper` importable, the model in the HF cache | Wired. Downloads nothing. |
| `whisper.cpp` | any host | `whisper-cli` on PATH, `--model` a ggml file | Wired. |
| `resolve` | Resolve | | A later backend. Exits 2 and says so. The MCP tool [`clip_transcription`](resolve-traps.md#clip_transcription) exports the transcription Resolve made of a pool clip, screened. |
| `fake` | any host | `--source` a JSON file of segments | For tests and for transcripts made elsewhere. |

A backend that cannot run exits 2 and names what is missing. `mlx-whisper`
uses `mlx-community/whisper-large-v3-turbo` (the model `vertcut transcribe`
uses) from the Hugging Face cache and never downloads: a missing
`mlx_whisper` module or an uncached model exits 2 and says so. `--model DIR`
(or a cached repo id) or `RPRESOLVE_WHISPER_MODEL` picks another. Measured on
an M-series Mac: a 53 s synthetic speech clip took 8.8 s including model load,
about 10 s per minute of audio. `whisper.cpp` takes `--model FILE` or
`RPRESOLVE_WHISPER_CPP_MODEL`, and wants audio it can read (a 16 kHz wav is
safest).

## A prompt for filler words

`--prompt TEXT` hands the engine opening text to continue from (`mlx-whisper`'s
`initial_prompt`, `whisper-cli`'s `--prompt`); the `transcribe` block records it.
Whisper leaves most filler words out of a transcript, so `trim-review` finds
none. A prompt that holds some makes it write them:

```sh
python3 -m rpresolve.transcribe MEDIA --backend mlx-whisper \
    --prompt "Um, uh, er, so, okay, like, you know, I mean, hmm." --out fillers.json
```

Measured with large-v3-turbo (2026-12-07) on two unscripted pieces to camera,
150 s and 24 s: the plain pass wrote no um or uh in either, the prompted pass
11 and 3. Thirteen of the 14 sat on sound at least 10 dB over the file's
floor; the other was a zero-length "um" at 0.0 s with nothing under it, the
prompt echoed. Six of the 14 came back under 0.2 probability, so that number
does not sort the real ones from the echo. On a scripted read with no fillers
it wrote none. The other words agreed with the plain pass at 0.99 and 0.95
(sequence ratio). Whisper does not repeat itself exactly from run to run, and
those are single runs.

Use the prompted file to find fillers (`trim-review --words fillers.json`) and
check each on the waveform. Keep captions and the paper edit on the plain pass.
For cut points, put the prompted file through `wordalign`: on one interview it
found 18 to 20 of 22 pause edges against 15 for the plain pass
([edit-assist.md](edit-assist.md#wordalign)).

## Output

`--out T.json` (default: stdout), `--srt T.srt`, `--txt T.txt`.

```json
{"language": "en", "text": "...", "transcribe": {"backend": "fake"},
 "segments": [{"start": 0.0, "end": 1.5, "text": "Hello there",
               "words": [{"word": "Hello", "start": 0.0, "end": 0.7}]}]}
```

Segments are sorted by start; empty ones are dropped. `words` appears only
when the backend has word times. This is the shape `cutlist.load_words`,
`wordsnap` and `pacing --words` read unchanged; `--srt` is what
`captionlint` and `pacing --captions` read. Segments without words give a
caption file and a text file but no word timings: `wordsnap` and `pacing`
need a backend with word times.
