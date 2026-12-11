#!/usr/bin/env python3
"""Check that resuming a KosmoTeX checkpoint gives the same PDF as a full run.

Generates a multi-file sample document, builds a pdflatex format with the
engine, runs once with checkpoints, then for edits early, in the middle and
late in the document: resumes the newest checkpoint from before the edit and
compares the result against a fresh full run, by text and page count, and by
rendered pixels when pdftoppm is available.

The engine finds its TeX tree through kpathsea, as any TeX Live binary does.
When it sits outside a TeX Live tree, point it at one first, e.g.:

    export TEXMFCNF=$(kpsewhich -var-value TEXMFDIST)/web2c

Usage: tests/resume_check.py <engine> [--keep]
"""
import glob, hashlib, os, shutil, signal, subprocess, sys, tempfile, time

CHAPTERS = 6
PARAGRAPHS = 40


def sample(root):
    """A deterministic two-column document across several input files."""
    os.makedirs(os.path.join(root, "chapters"))
    words = ("checkpoint resume engine page offset source edit output shipped "
             "typeset paragraph column reference figure table theorem proof").split()
    for chapter in range(1, CHAPTERS + 1):
        body = [f"\\section{{Chapter {chapter}}}\\label{{chapter{chapter}}}"]
        for paragraph in range(PARAGRAPHS):
            sentence = " ".join(words[(chapter * 7 + paragraph * 3 + k) % len(words)] for k in range(60))
            body.append(f"Paragraph {chapter}.{paragraph}: {sentence}. "
                        f"See Section~\\ref{{chapter{1 + chapter % CHAPTERS}}} and "
                        f"\\(\\sum_{{i=1}}^{{{paragraph + 2}}} i^2 = {sum(i * i for i in range(1, paragraph + 3))}\\).\n")
        open(os.path.join(root, "chapters", f"chapter{chapter}.tex"), "w").write("\n\n".join(body))
    inputs = "\n".join(f"\\input{{chapters/chapter{c}}}" for c in range(1, CHAPTERS + 1))
    open(os.path.join(root, "main.tex"), "w").write(
        "\\documentclass[twocolumn]{article}\n\\usepackage{amsmath}\n\\usepackage[hidelinks]{hyperref}\n"
        f"\\begin{{document}}\n\\tableofcontents\n{inputs}\n\\end{{document}}\n")


class Engine:
    def __init__(self, binary, formats):
        self.binary = binary
        self.formats = formats

    def run(self, cwd, checkpoints=None):
        env = dict(os.environ, TEXFORMATS=f"{self.formats}:")
        env.pop("KOSMOTEX_CHECKPOINT_DIR", None)
        if checkpoints:
            env["KOSMOTEX_CHECKPOINT_DIR"] = checkpoints
        started = time.perf_counter()
        code = subprocess.run([self.binary, "-fmt=pdflatex", "-progname=pdflatex", "-interaction=nonstopmode",
                               "-halt-on-error", "main.tex"], cwd=cwd, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        return code, time.perf_counter() - started


def records(directory):
    found = []
    for path in sorted(glob.glob(f"{directory}/page-*.ckpt")):
        record = {"reads": {}, "fifo": path.replace(".ckpt", ".fifo")}
        for line in open(path):
            kind, *rest = line.rstrip("\n").split("\t")
            if kind in ("pid", "page"):
                record[kind] = int(rest[0])
            elif kind == "in":
                record["reads"][rest[1]] = max(record["reads"].get(rest[1], 0), int(rest[0]))
        found.append(record)
    return found


def stop(directory):
    for record in records(directory):
        try:
            os.kill(record["pid"], signal.SIGKILL)
        except ProcessLookupError:
            pass


def pdf_text(pdf):
    return subprocess.run(["pdftotext", pdf, "-"], capture_output=True, text=True, check=True).stdout


def rendered(pdf, into):
    if not shutil.which("pdftoppm"):
        return None
    os.makedirs(into, exist_ok=True)
    subprocess.run(["pdftoppm", "-r", "40", "-png", pdf, os.path.join(into, "p")], check=True)
    return [hashlib.sha256(open(p, "rb").read()).hexdigest() for p in sorted(glob.glob(f"{into}/p*.png"))]


def trial(engine, base, scratch, relative, label):
    work, checkpoints, fresh = (os.path.join(scratch, name) for name in ("work", "ckpt", "fresh"))
    for path in (work, checkpoints, fresh):
        shutil.rmtree(path, ignore_errors=True)
    shutil.copytree(base, work)
    os.makedirs(checkpoints)
    code, first = engine.run(work, checkpoints)
    assert code == 0, "the checkpointed run failed"
    time.sleep(0.2)
    try:
        target = os.path.join(work, relative)
        before = open(target, "rb").read()
        at = before.index(b". ", len(before) // 2) + 1
        marker = f" Edited {label}.".encode()
        open(target + ".new", "wb").write(before[:at] + marker + before[at:])
        os.replace(target + ".new", target)  # editors replace files on save

        valid = [r for r in records(checkpoints) if r["reads"].get(relative, 0) <= at]
        # An edit before every checkpoint's reads cannot resume: run in full.
        chosen = valid[-1] if valid else {"page": 0}
        for record in records(checkpoints):
            if record["page"] > chosen["page"]:
                os.kill(record["pid"], signal.SIGKILL)
                os.unlink(record["fifo"])
        finished = set(glob.glob(f"{checkpoints}/done-*"))
        started = time.perf_counter()
        if not valid:
            assert engine.run(work, checkpoints)[0] == 0, "the full rerun failed"
        else:
            fd = os.open(chosen["fifo"], os.O_WRONLY | os.O_NONBLOCK)
            os.write(fd, b"r")
            os.close(fd)
            while not set(glob.glob(f"{checkpoints}/done-*")) - finished:
                if time.perf_counter() - started > 60:
                    raise TimeoutError("the resumed run did not finish")
                time.sleep(0.002)
        resumed = time.perf_counter() - started
        time.sleep(0.1)
    finally:
        stop(checkpoints)

    shutil.copytree(work, fresh, ignore=shutil.ignore_patterns("main.pdf"))
    shutil.copy(os.path.join(base, "main.aux"), os.path.join(fresh, "main.aux"))
    _, full = engine.run(fresh)
    a, b = os.path.join(work, "main.pdf"), os.path.join(fresh, "main.pdf")
    same_text = pdf_text(a) == pdf_text(b) and marker.decode().split()[-1] in pdf_text(a).replace("\n", " ")
    pixels_a, pixels_b = rendered(a, os.path.join(scratch, "img-a")), rendered(b, os.path.join(scratch, "img-b"))
    shutil.rmtree(os.path.join(scratch, "img-a"), ignore_errors=True)
    shutil.rmtree(os.path.join(scratch, "img-b"), ignore_errors=True)
    same_pixels = pixels_a == pixels_b
    pages = len(pixels_a) if pixels_a else "?"
    print(f"{label:6} {relative}: resumed page {chosen['page']} of {pages} in {resumed:.3f}s "
          f"(full run {full:.3f}s, checkpointed first run {first:.3f}s); "
          f"text {'same' if same_text else 'DIFFERENT'}, pixels "
          f"{'same' if same_pixels else 'DIFFERENT'}{'' if pixels_a is not None else ' (pdftoppm missing)'}")
    return same_text and same_pixels


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    binary = os.path.abspath(sys.argv[1])
    scratch = tempfile.mkdtemp(prefix="kosmotex-check-")
    try:
        formats = os.path.join(scratch, "fmt")
        os.makedirs(formats)
        subprocess.run([binary, "-ini", "-etex", "-jobname=pdflatex", "-progname=pdflatex",
                        "-interaction=nonstopmode", "pdflatex.ini"], cwd=formats, check=True,
                       stdout=subprocess.DEVNULL)
        engine = Engine(binary, formats)
        base = os.path.join(scratch, "base")
        sample(base)
        for _ in range(2):  # settle the table of contents and references
            assert engine.run(base)[0] == 0, "the sample document failed to build"
        ok = True
        for relative, label in (("chapters/chapter1.tex", "early"), ("chapters/chapter3.tex", "middle"),
                                ("chapters/chapter6.tex", "late")):
            ok &= trial(engine, base, scratch, relative, label)
        print("PASS" if ok else "FAIL")
        return 0 if ok else 1
    finally:
        if "--keep" not in sys.argv:
            shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
