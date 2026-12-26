# Third-party code

## samuelgursky/davinci-resolve-mcp

Parts of these files are adapted from https://github.com/samuelgursky/davinci-resolve-mcp,
`src/server.py` and `src/utils/cdl.py` at commit
`1cd70e4543062e90c0bba04710f67ca0a72b95c5`:

- `production/rpresolve/gradewrite.py`: the SetCDL payload as text, the node check
  before SetCDL, CopyGrades, grade versions, takes and colour groups
- `production/rpresolve/framewrite.py`: putting the playhead and current timeline back
  after a frame capture, and checking the file on disk
- `production/rpresolve/traps.py`: the method of `src/utils/api_truth.py`, a ledger of
  verified traps whose notice goes onto the result of the tool that calls the symbol, and
  the timeline pin re-check of `src/server.py` (`TIMELINE_PIN_LOST`, its issues 382 and
  408), which refuses a write when a different timeline became current
- `production/rpresolve/grade.py`: reading the colour group's pre-clip and post-clip graphs
  back around a grade apply, after the ledger entry "Graph.ApplyGradeFromDRX (grade lands
  in another graph)" (its issue 319) and `tests/test_drx_apply_readback.py`

And from `src/utils/render_check.py` at commit
`075e1cbc86a39b0735262b7474bed676a449a52a`:

- `production/rpresolve/qc.py`: the three questions asked of a rendered file (the frames
  it holds, whether it decodes at the start, middle and end, whether it was written by
  this render), the one-frame framemd5 decode and its seek points half a frame early. The
  frame count here is counted from the file's packets, not read from its header, and a
  start time stands in for its record of the file before the render start
  (`src/utils/render_start.py`), which is not ported

The Resolve calls and the quirks were lifted. The framework was not. The plan, guard,
journal and read-back are this toolkit's own.

```
MIT License

Copyright (c) 2025-2026 DaVinci Resolve MCP Contributors and Bradford Operations LLC

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## browser-use/video-use

`production/rpresolve/cmd_cut_sheet.py` follows the method of
https://github.com/browser-use/video-use, the self-evaluation step of its `SKILL.md` and
`helpers/timeline_view.py` at commit `43cfc566833548093455c9d4a46bd69913b7e552`: look at
the rendered output, not the sources, 1.5 s either side of every cut, as a filmstrip over
a waveform. The method was lifted. No code was: that helper draws with Pillow and numpy,
this command with ffmpeg filters.

```
MIT License

Copyright (c) 2026 Browser Use

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
