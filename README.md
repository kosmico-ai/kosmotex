# KosmoTeX

KosmoTeX is pdfTeX with page checkpoints, for live LaTeX preview in [Kosmico](https://github.com/kosmico-ai). After an edit it resumes from the page before the change, instead of typesetting the whole document again.

It is pdfTeX 1.40.28 from TeX Live 2025, with one small patch. Its output is pdfTeX's output: a resumed run produces the same PDF as a full run of the edited source.

## How it works

Checkpoints are off unless `KOSMOTEX_CHECKPOINT_DIR` names a directory. With it set:

1. **Tracking.** The engine records every TeX input it opens, and every file it writes: the PDF, `.log`, `.aux` and `\openout` files.
2. **Checkpoint per page.** After each shipped page it flushes its outputs, records how far it has read in each input and how much it has written to each output, then calls `fork()`. The child sleeps as that page's checkpoint. The parent keeps typesetting.
3. **Resume.** A driver writes `r` to a checkpoint's FIFO. The checkpoint forks again, and the new process:
   - truncates every output back to the recorded size;
   - reopens every open input by path at the recorded offset (an editor replaces a file on save, so the old handle would still read the old text);
   - carries on typesetting.

   The checkpoint stays asleep for the next edit.

A checkpoint is valid for an edit when every byte it read comes before the first changed byte. The driver resumes the newest valid one and stops the later ones.

### Files in the checkpoint directory

| File | Content |
|---|---|
| `page-NNNN.ckpt` | `pid`, `page`, then one line per file: `in` or `out`, byte offset, path, tab-separated |
| `page-NNNN.fifo` | Write `r` to resume from this page, `q` to end the checkpoint |
| `done-PID` | Created when the process PID finishes |

The driver owns the lifecycle. It must stop checkpoints it no longer needs; killing their process IDs is enough.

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

The test generates a 27-page two-column sample document and edits it early, in the middle and late. Each time it resumes a checkpoint and compares the result with a fresh full run, by text and by rendered pixels. It needs `pdftotext`, and `pdftoppm` for the pixel comparison.

## Changes from pdfTeX

| File | Change |
|---|---|
| `texk/web2c/lib/openclose.c` | Track opened inputs and outputs, and how far each got when it closed |
| `texk/web2c/pdftexdir/pdftex.web` | Checkpoint after each page in `ship_out` |
| `texk/web2c/pdftexdir/pdftex.defines`, `texk/web2c/texmfmp.h` | Declare the checkpoint procedure |
| `src/kosmotex-checkpoint.c` | Checkpoint, record and resume |

## License

pdfTeX is free software under the GNU General Public License, version 2 or later. KosmoTeX's changes are under the same license. See [LICENSE](LICENSE).

TeX is a trademark of the American Mathematical Society. As Knuth's terms require, this modified program is not called TeX.
