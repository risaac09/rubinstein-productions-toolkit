# Third-party code

## samuelgursky/davinci-resolve-mcp

Parts of these files are adapted from https://github.com/samuelgursky/davinci-resolve-mcp,
`src/server.py` and `src/utils/cdl.py` at commit
`1cd70e4543062e90c0bba04710f67ca0a72b95c5`:

- `production/rpresolve/gradewrite.py`: the SetCDL payload as text, the node check
  before SetCDL, CopyGrades, grade versions, takes and colour groups
- `production/rpresolve/framewrite.py`: putting the playhead and current timeline back
  after a frame capture, and checking the file on disk
- `production/rpresolve/titlewrite.py`: setting a Text+ title's text on its StyledText
  input with a bare SetInput, outside Comp.Lock()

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
