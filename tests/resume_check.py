#!/usr/bin/env python3
"""Check that resuming a KosmoTeX checkpoint gives the same output as a full run.

Generates a multi-file sample document and builds a pdflatex format with the
engine. A small driver then runs the engine the way an editor would, over the
report pipe and lifeline described in src/kosmotex-checkpoint.c, and checks:

- edits: ten edits in a row, early, middle and late in the document, each
  resumed from the newest valid checkpoint and compared with a fresh full run
  by text, rendered pixels (when pdftoppm is available) and SyncTeX;
- errors: an edit that stops the run, then the fix, resumed from the same
  checkpoints;
- limit: with KOSMOTEX_CHECKPOINT_LIMIT, the checkpoints kept stay within it
  and still resume exactly;
- sandbox: a resumed run keeps the preview's file and shell-escape limits;
- leaks: closing the lifeline ends every checkpoint;
- overhead: a checkpointed run against a plain one (reported, not enforced).

The engine finds its TeX tree through kpathsea, as any TeX Live binary does.
When it sits outside a TeX Live tree, point it at one first (see README).

Usage: tests/resume_check.py <engine> [--keep]
"""
import glob, hashlib, os, re, shutil, signal, statistics, subprocess, sys, tempfile, threading, time

CHAPTERS = 6
PARAGRAPHS = 40
ARGS = ["-fmt=pdflatex", "-progname=pdflatex", "-interaction=nonstopmode", "-halt-on-error", "-synctex=-1"]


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


def sources(root):
    return {os.path.relpath(p, root): open(p, "rb").read()
            for p in glob.glob(f"{root}/**/*.tex", recursive=True)}


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class Engine:
    def __init__(self, binary, formats):
        self.binary = binary
        self.env = dict(os.environ, TEXFORMATS=f"{formats}:")
        for name in ("KOSMOTEX_REPORT_FD", "KOSMOTEX_LIFELINE_FD", "KOSMOTEX_CHECKPOINT_LIMIT",
                     "KOSMOTEX_CHECKPOINT_INTERVAL"):
            self.env.pop(name, None)

    def run(self, cwd):
        started = time.perf_counter()
        code = subprocess.run([self.binary, *ARGS, "main.tex"], cwd=cwd, env=self.env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        return code, time.perf_counter() - started


class Session:
    """A minimal driver: one document, its checkpoints, and the report pipe."""

    def __init__(self, engine, work, limit=None, interval=None, env=None):
        self.engine, self.work = engine, work
        self.report_read, self.report_write = os.pipe()
        self.lifeline_read, self.lifeline_write = os.pipe()
        self.env = dict(engine.env, KOSMOTEX_REPORT_FD=str(self.report_write),
                        KOSMOTEX_LIFELINE_FD=str(self.lifeline_read))
        if limit:
            self.env["KOSMOTEX_CHECKPOINT_LIMIT"] = str(limit)
        if interval is not None:
            self.env["KOSMOTEX_CHECKPOINT_INTERVAL"] = str(interval)
        self.env.update(env or {})
        self.checkpoints = {}  # pid -> {page, reads, generation}
        self.seen = []         # every checkpoint pid ever reported
        self.dropped = set()
        self.runs, self.ended = set(), set()
        self.generation = None
        self.changed = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        lines = os.fdopen(self.report_read, "r", errors="replace")
        pending = None
        for line in lines:
            fields = line.rstrip("\n").split("\t")
            with self.changed:
                if pending:
                    kind, offset, path = fields[0], int(fields[1]), os.path.normpath(fields[2])
                    if kind == "in":
                        pending["reads"][path] = max(pending["reads"].get(path, 0), offset)
                    pending["left"] -= 1
                    if pending["left"] == 0:
                        pending = None
                elif fields[0] == "checkpoint":
                    pid = int(fields[2])
                    pending = {"page": int(fields[1]), "reads": {}, "left": int(fields[3]),
                               "generation": self.generation}
                    self.checkpoints[pid] = pending
                    self.seen.append(pid)
                    if pending["left"] == 0:
                        pending = None
                elif fields[0] == "drop":
                    self.checkpoints.pop(int(fields[1]), None)
                    self.dropped.add(int(fields[1]))
                elif fields[0] == "run":
                    self.runs.add(int(fields[1]))
                elif fields[0] == "end":
                    self.ended.add(int(fields[1]))
                self.changed.notify_all()

    def _wait(self, predicate, what):
        with self.changed:
            if not self.changed.wait_for(predicate, timeout=60):
                raise TimeoutError(what)

    def full(self):
        """Stop every checkpoint and typeset from the start."""
        self.stop(lambda checkpoint: True)
        # What this run reads: the sources, and the previous pass's .aux, .toc...
        self.generation = {"sources": sources(self.work), "prelude": {
            name: open(os.path.join(self.work, name), "rb").read()
            for name in os.listdir(self.work)
            if os.path.isfile(os.path.join(self.work, name)) and not name.endswith((".tex", ".pdf", ".log"))}}
        started = time.perf_counter()
        process = subprocess.Popen([self.engine.binary, *ARGS, "main.tex"], cwd=self.work, env=self.env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   pass_fds=(self.report_write, self.lifeline_read), start_new_session=True)
        process.wait()
        self._wait(lambda: process.pid in self.ended or process.returncode != 0, "the full run did not report its end")
        return process.returncode, time.perf_counter() - started, None

    def valid(self, checkpoint):
        """Every byte this checkpoint read is unchanged on disk."""
        now = sources(self.work)
        before = checkpoint["generation"]["sources"]
        for path, consumed in checkpoint["reads"].items():
            if path in before and before[path][:consumed] != now.get(path, b"")[:consumed]:
                return False
        return True

    def stop(self, which):
        with self.changed:
            doomed = [pid for pid, checkpoint in self.checkpoints.items() if which(checkpoint)]
            for pid in doomed:
                del self.checkpoints[pid]
        for pid in doomed:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def update(self):
        """Bring the PDF up to date with the sources, as an editor would after a save."""
        with self.changed:
            candidates = sorted(((c["page"], pid) for pid, c in self.checkpoints.items()
                                 if self.valid(c)), reverse=True)
        if not candidates:
            return self.full()
        page, pid = candidates[0]
        chosen = self.checkpoints[pid]
        self.stop(lambda checkpoint: checkpoint["page"] > page)
        # A resumed run reads today's sources, and the .aux, .toc... its checkpoint read.
        self.generation = {"sources": sources(self.work), "prelude": chosen["generation"]["prelude"]}
        runs = set(self.runs)
        started = time.perf_counter()
        os.kill(pid, signal.SIGUSR1)
        self._wait(lambda: self.runs - runs, "the checkpoint did not resume")
        run = next(iter(self.runs - runs))
        self._wait(lambda: run in self.ended, "the resumed run did not finish")
        return 0, time.perf_counter() - started, page

    def close(self):
        """End the session the way a crash would: only the lifeline closes."""
        os.close(self.lifeline_write)
        deadline = time.time() + 5
        while time.time() < deadline and any(alive(pid) for pid in self.seen):
            time.sleep(0.02)
        os.close(self.lifeline_read)
        os.close(self.report_write)
        return [pid for pid in self.seen if alive(pid)]


def pdf_text(pdf):
    return subprocess.run(["pdftotext", pdf, "-"], capture_output=True, text=True, check=True).stdout


def rendered(pdf, into):
    if not shutil.which("pdftoppm"):
        return None
    shutil.rmtree(into, ignore_errors=True)
    os.makedirs(into)
    subprocess.run(["pdftoppm", "-r", "40", "-png", pdf, os.path.join(into, "p")], check=True)
    hashes = [hashlib.sha256(open(p, "rb").read()).hexdigest() for p in sorted(glob.glob(f"{into}/p*.png"))]
    shutil.rmtree(into)
    return hashes


def synctex(directory):
    path = os.path.join(directory, "main.synctex")
    if not os.path.exists(path) or glob.glob(f"{directory}/*(busy)"):
        return None
    return open(path, "rb").read().replace(os.path.realpath(directory).encode(), b"DIR").replace(
        directory.encode(), b"DIR")


def compare(session, engine, scratch, marker):
    """The session's output against a fresh full run of the same inputs."""
    # Same path length as the session's folder: SyncTeX records byte counts.
    work = session.work
    fresh = os.path.join(scratch, "fresh", os.path.basename(work))
    shutil.rmtree(fresh, ignore_errors=True)
    shutil.copytree(work, fresh, ignore=shutil.ignore_patterns("main.pdf", "main.synctex"))
    for name, content in session.generation["prelude"].items():
        open(os.path.join(fresh, name), "wb").write(content)
    code, full = engine.run(fresh)
    assert code == 0, "the reference run failed"
    a, b = os.path.join(work, "main.pdf"), os.path.join(fresh, "main.pdf")
    text = pdf_text(a)
    same_text = text == pdf_text(b) and (marker is None or marker in text.replace("\n", " "))
    pixels_a, pixels_b = rendered(a, os.path.join(scratch, "img-a")), rendered(b, os.path.join(scratch, "img-b"))
    sync_a, sync_b = synctex(work), synctex(fresh)
    checks = {"text": same_text, "pixels": pixels_a == pixels_b, "synctex": sync_a is not None and sync_a == sync_b}
    return checks, full, len(pixels_a) if pixels_a else "?"


def edit(work, relative, fraction, text):
    """Insert TEXT after the sentence nearest FRACTION of the file, replacing the file as editors do."""
    target = os.path.join(work, relative)
    before = open(target, "rb").read()
    at = before.index(b". ", int(len(before) * fraction)) + 1
    open(target + ".new", "wb").write(before[:at] + text.encode() + before[at:])
    os.replace(target + ".new", target)
    return before


def report(label, checks, seconds, page, full, pages):
    where = f"resumed page {page} of {pages}" if page is not None else f"full run of {pages} pages"
    verdict = ", ".join(f"{name} {'same' if ok else 'DIFFERENT'}" for name, ok in checks.items())
    print(f"  {label:28} {where} in {seconds:.3f}s (full {full:.3f}s); {verdict}")
    return all(checks.values())


def edits(engine, base, scratch):
    print("edits")
    work = os.path.join(scratch, "works", "edits")
    shutil.copytree(base, work)
    session = Session(engine, work)
    ok = True
    try:
        assert session.full()[0] == 0, "the checkpointed run failed"
        plan = [(1, 0.5), (3, 0.5), (6, 0.5), (3, 0.2), (5, 0.8), (2, 0.5), (6, 0.1), (4, 0.6), (1, 0.9), (5, 0.3)]
        for number, (chapter, fraction) in enumerate(plan, 1):
            relative = f"chapters/chapter{chapter}.tex"
            marker = f"Editnumber{number}"
            edit(work, relative, fraction, f" {marker}.")
            code, seconds, page = session.update()
            checks, full, pages = compare(session, engine, scratch, marker)
            ok &= report(f"{number:2}. {relative} at {fraction:.0%}", checks, seconds, page, full, pages)
    finally:
        leaked = session.close()
    print(f"  leaked processes: {len(leaked)}")
    return ok and not leaked


def errors(engine, base, scratch):
    print("errors")
    work = os.path.join(scratch, "works", "errors")
    shutil.copytree(base, work)
    session = Session(engine, work)
    ok = True
    try:
        assert session.full()[0] == 0, "the checkpointed run failed"
        relative = "chapters/chapter4.tex"
        before = edit(work, relative, 0.5, " \\input{no-such-file}")
        session.update()
        log = open(os.path.join(work, "main.log"), errors="replace").read()
        stopped = "no-such-file" in log and "Emergency stop" in log
        print(f"  the broken edit {'stopped the run' if stopped else 'DID NOT stop the run'}")
        if not stopped:
            print("    " + "\n    ".join(log.splitlines()[-12:]))
        ok &= stopped
        open(os.path.join(work, relative + ".new"), "wb").write(before)
        os.replace(os.path.join(work, relative + ".new"), os.path.join(work, relative))
        code, seconds, page = session.update()
        checks, full, pages = compare(session, engine, scratch, None)
        ok &= report("fixed, resumed again", checks, seconds, page, full, pages)
        ok &= page is not None
    finally:
        leaked = session.close()
    print(f"  leaked processes: {len(leaked)}")
    return ok and not leaked


def limit(engine, base, scratch, cap=8):
    print(f"limit {cap}")
    work = os.path.join(scratch, "works", "limit")
    shutil.copytree(base, work)
    session = Session(engine, work, limit=cap, interval=0)  # every page, to reach the limit
    ok = True
    try:
        assert session.full()[0] == 0, "the checkpointed run failed"
        pages = sorted(c["page"] for c in session.checkpoints.values())
        dead = all(not alive(pid) for pid in session.dropped)
        print(f"  kept pages {pages}; {len(session.dropped)} dropped, {'all ended' if dead else 'SOME STILL RUNNING'}")
        ok &= len(pages) <= cap and dead
        edit(work, "chapters/chapter5.tex", 0.5, " Editlimit.")
        code, seconds, page = session.update()
        checks, full, total = compare(session, engine, scratch, "Editlimit")
        ok &= report("chapter5 at 50%", checks, seconds, page, full, total)
    finally:
        leaked = session.close()
    print(f"  leaked processes: {len(leaked)}")
    return ok and not leaked


def sandbox(engine, base, scratch):
    """Kosmico's previews run with paranoid file access and no shell escape."""
    print("sandbox")
    work = os.path.join(scratch, "works", "sandbox")
    shutil.copytree(base, work)
    session = Session(engine, work, env={"openin_any": "p", "openout_any": "p"})
    try:
        assert session.full()[0] == 0, "the checkpointed run failed"
        edit(work, "chapters/chapter5.tex", 0.5,
             " \\immediate\\write18{touch shell-escaped}"
             "\\newwrite\\escape\\immediate\\openout\\escape=../escaped.txt"
             "\\immediate\\write\\escape{x}\\immediate\\closeout\\escape.")
        code, seconds, page = session.update()
        log = open(os.path.join(work, "main.log"), errors="replace").read()
        shell = not glob.glob(f"{scratch}/**/shell-escaped", recursive=True)
        write = not os.path.exists(os.path.join(work, "..", "escaped.txt")) and "escaped.txt" in log
        print(f"  resumed page {page}: shell escape {'refused' if shell else 'RAN'}, "
              f"write outside the folder {'refused' if write else 'ALLOWED'}")
        ok = page is not None and shell and write
    finally:
        leaked = session.close()
    print(f"  leaked processes: {len(leaked)}")
    return ok and not leaked


def overhead(engine, base, scratch, repeats=9):
    work = os.path.join(scratch, "works", "overhead")
    shutil.copytree(base, work)
    print("overhead (median of %d runs)" % repeats)
    plain = statistics.median(engine.run(work)[1] for _ in range(repeats))
    print(f"  plain run           {plain:.3f}s")
    for interval in (0, 50, 100):
        times, counts = [], []
        for _ in range(repeats):
            session = Session(engine, work, interval=interval)
            times.append(session.full()[1])
            counts.append(len(session.seen))
            session.close()
        median = statistics.median(times)
        print(f"  every {interval:3} ms        {median:.3f}s, {100 * (median - plain) / plain:+.1f}%, "
              f"{statistics.median(counts):.0f} checkpoints")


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
        ok = edits(engine, base, scratch)
        ok &= errors(engine, base, scratch)
        ok &= limit(engine, base, scratch)
        ok &= sandbox(engine, base, scratch)
        overhead(engine, base, scratch)
        print("PASS" if ok else "FAIL")
        return 0 if ok else 1
    finally:
        if "--keep" not in sys.argv:
            shutil.rmtree(scratch, ignore_errors=True)
        else:
            print(f"kept {scratch}")


if __name__ == "__main__":
    sys.exit(main())
