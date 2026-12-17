r"""Build-time check for templates/index.html (and any other HTML page given).

1. Every <script> block is closed by a real <\/script>. A mistyped closing tag (1.3.6 shipped <\/script>)
   leaves the block open to the end of the file, and the browser then fails to run it.
2. Every inline script block passes "node --check".
3. No stray "<\/script" text inside a script block, and no "<" + backslash + "/script" anywhere.

Usage: python _packaging/check_html_scripts.py [file.html ...]   (default: templates/index.html)
Exit code 0 = OK, 1 = problem (the build must stop).
"""
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OPEN = re.compile(r"<script\b([^>]*)>", re.I)
CLOSE = re.compile(r"<\/script\s*>", re.I)
BAD_CLOSE = "<" + chr(92) + "/script"


def blocks(text, name):
    """Return (list of (line, attrs, body), list of problems)."""
    out, problems = [], []
    pos = 0
    while True:
        m = OPEN.search(text, pos)
        if not m:
            break
        line = text.count("\n", 0, m.start()) + 1
        c = CLOSE.search(text, m.end())
        nxt = OPEN.search(text, m.end())
        if not c:
            problems.append(("%s line %d: <script> is never closed by <" + "/script>") % (name, line))
            break
        if nxt and nxt.start() < c.start():
            problems.append("%s line %d: <script> is not closed before the next <script> on line %d"
                            % (name, line, text.count("\n", 0, nxt.start()) + 1))
            pos = nxt.start()
            continue
        out.append((line, m.group(1), text[m.end():c.start()]))
        pos = c.end()
    # closing tags that do not belong to a block
    return out, problems


def check(path):
    text = Path(path).read_text(encoding="utf-8")
    name = str(path)
    problems = []
    if BAD_CLOSE in text.lower():
        problems.append("%s: contains %s (a backslash before /script), which does not close a script" % (name, BAD_CLOSE))
    bs, probs = blocks(text, name)
    problems += probs
    opens = len(OPEN.findall(text))
    closes = len(CLOSE.findall(text))
    if opens != closes:
        problems.append(("%s: %d <script> but %d <" + "/script>") % (name, opens, closes))
    node = shutil.which("node")
    checked = 0
    for line, attrs, body in bs:
        if re.search(r"\bsrc\s*=", attrs, re.I) or not body.strip():
            continue
        if node:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                f.write(body)
                tmp = f.name
            r = subprocess.run([node, "--check", tmp], capture_output=True, text=True)
            Path(tmp).unlink(missing_ok=True)
            checked += 1
            if r.returncode != 0:
                problems.append("%s line %d: node --check failed:\n%s" % (name, line, (r.stderr or r.stdout).strip()[:1500]))
        else:
            problems.append("node was not found, so the script blocks could not be checked")
            break
    return len(bs), checked, problems


def main(argv):
    files = argv[1:] or [str(ROOT / "templates" / "index.html")]
    bad = False
    for f in files:
        n, checked, problems = check(f)
        if problems:
            bad = True
            print("SCRIPT CHECK FAILED: %s" % f)
            for p in problems:
                print("  " + p)
        else:
            print("script check OK: %s (%d script blocks, %d inline blocks checked with node --check)" % (f, n, checked))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
