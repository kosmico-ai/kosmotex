# KosmoTeX

KosmoTeX is pdfTeX with page checkpoints, for live LaTeX preview in [Kosmico](https://github.com/kosmico-ai). After an edit it resumes from the page before the change, instead of typesetting the whole document again.

It is pdfTeX 1.40.28 from TeX Live 2025, with one small patch. Its output is pdfTeX's output: a resumed run produces the same PDF as a full run of the edited source.

## How it works

Checkpoints are off unless `KOSMOTEX_REPORT_FD` names a writable file descriptor, normally a pipe the driver reads. With it set:

1. **Tracking.** The engine records every TeX input it opens, and every file it writes: the PDF, `.log`, `.aux`, `\openout` files and SyncTeX.
2. **Checkpoints.** After a shipped page it flushes its outputs, notes how far it has read in each input and how much it has written to each output, then calls `fork()`. The child sleeps as that page's checkpoint. The parent reports it on the pipe and keeps typesetting.
3. **Resume.** The driver sends a checkpoint `SIGUSR1`. The checkpoint forks again, and the new process:
   - truncates every output back to the recorded size (or, if the file was renamed or removed since, starts a new one from the bytes written up to the checkpoint);
   - reopens every open input by path at the recorded offset (an editor replaces a file on save, so the old handle would still read the old text);
   - carries on typesetting.

   The checkpoint stays asleep for the next edit. `SIGTERM` ends it.

A checkpoint is valid for an edit when every byte it read is unchanged. The driver resumes the newest valid one and stops the later ones.

Files the run writes and also reads, such as `.aux` and `.toc`, are read before the first page. A resumed run therefore sees the same versions as the run its checkpoint came from, just as a full run would. The driver should leave those files out when it looks for changes, and start over when it wants a new `.aux`.

### Environment

| Variable | Meaning |
|---|---|
| `KOSMOTEX_REPORT_FD` | Descriptor the engine reports on. Required to enable checkpoints |
| `KOSMOTEX_LIFELINE_FD` | Read end of a pipe the driver holds open. Checkpoints exit as soon as it closes, so they never outlive the driver, even if it crashes |
| `KOSMOTEX_CHECKPOINT_INTERVAL` | Milliseconds of typesetting between checkpoints, default 50. `0` checkpoints every page |
| `KOSMOTEX_CHECKPOINT_LIMIT` | Most checkpoints a document keeps, default 60 |

Each checkpoint costs a `fork()` and the copy-on-write after it. Spacing them by typesetting time bounds that cost, and it bounds how much a resume has to retypeset. The clock counts typesetting only, so the time a checkpoint sleeps between edits doesn't count. At the limit, the engine ends every other checkpoint and widens the spacing, so the checkpoints stay spread over the whole document.

SyncTeX is written uncompressed while checkpoints are on, because a checkpoint can only resume a plain file.

### Report lines

Tab-separated. Only the process that is typesetting writes, so lines never interleave as long as the driver runs one resume at a time.

| Line | Meaning |
|---|---|
| `checkpoint PAGE PID N` | A checkpoint after PAGE pages. The next N lines are `in` or `out`, a byte offset, and a path |
| `drop PID` | The engine ended this checkpoint to stay within the limit |
| `run PID PAGE` | A resumed run started from the checkpoint at PAGE |
| `end PID HISTORY` | The run finished. HISTORY is TeX's outcome: 0 clean, 1 warnings, 2 errors, 3 fatal; like pdfTeX, 2 or more is a failed run |

## Building

```bash
scripts/build.sh
```

The script:
- fetches the pinned TeX Live source (`TEXLIVE_SOURCE_COMMIT`, about 150 MB of a sparse checkout);
- applies `patches/kosmotex.patch` and adds `src/kosmotex-checkpoint.c`;
- builds kpathsea, the libraries pdfTeX needs, and pdfTeX.

The result is `dist/kosmotex-<target triple>`. It needs a C/C++ toolchain, `make` and `git`. It runs on macOS and Linux only, since checkpoints use `fork()`.

The engine needs its own `pdflatex.fmt`, because a patched engine cannot load another build's format:

```bash
kosmotex -ini -etex -jobname=pdflatex -progname=pdflatex pdflatex.ini
```

## Testing

```bash
# Point the engine at an installed TeX tree.
for var in TEXMFROOT TEXMFDIST TEXMFSYSVAR TEXMFSYSCONFIG; do
  export "$var=$(kpsewhich -var-value "$var")"
done
export TEXMFCNF="$TEXMFDIST/web2c"
python3 tests/resume_check.py dist/kosmotex-<target triple>
```

The test generates a 27-page two-column sample document and drives the engine the way an editor would, over the report pipe and lifeline. It checks:
- ten edits in a row, each resumed and compared with a fresh full run by text, rendered pixels and SyncTeX;
- an edit that stops the run, then the fix, resumed from the checkpoints before it;
- that the limit holds;
- that a resumed run keeps the preview sandbox (`openin_any=p`, `openout_any=p`, restricted shell escape);
- that closing the lifeline ends every checkpoint.

It also reports the overhead against a plain run. It needs `pdftotext`, and `pdftoppm` for the pixel comparison.

## Changes from pdfTeX

| File | Change |
|---|---|
| `texk/web2c/lib/openclose.c` | Track opened inputs and outputs, and how far each got when it closed |
| `texk/web2c/pdftexdir/pdftex.web` | Checkpoint after each page in `ship_out` |
| `texk/web2c/synctexdir/synctex.c` | Write SyncTeX uncompressed while checkpoints are on, and track it |
| `texk/web2c/pdftexdir/pdftex.defines`, `texk/web2c/texmfmp.h` | Declare the checkpoint procedure |
| `src/kosmotex-checkpoint.c` | Checkpoint, report and resume |

## License

pdfTeX is free software under the GNU General Public License, version 2 or later. KosmoTeX's changes are under the same license. See [LICENSE](LICENSE).

TeX is a trademark of the American Mathematical Society. As Knuth's terms require, this modified program is not called TeX.
