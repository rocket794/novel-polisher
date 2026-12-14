"""Static check: the launcher setup page (PAGE_HTML in updater.py) must be valid.

Renders PAGE_HTML exactly as Python does at runtime (via ast, so raw/non-raw prefixes and
escapes are handled the same way), checks that the page has a proper </script> end tag and
no stray backslash before it, extracts the <script> body and runs 'node --check' on it.
Usage: python _packaging/check_setup_page.py [path/to/updater.py]
"""
import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile

BS = chr(92)
here = os.path.dirname(os.path.abspath(__file__))
path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(here), "updater.py")
tree = ast.parse(open(path, encoding="utf-8").read(), path)
page = None
for node in tree.body:
    if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "PAGE_HTML" for t in node.targets):
        page = ast.literal_eval(node.value)
if page is None:
    sys.exit("FAIL: PAGE_HTML not found in " + path)
errors = []
if "<" + BS + "/script" in page:
    errors.append("the page contains " + repr("<" + BS + "/script") + " (a stray backslash), so the browser never sees the end of the script")
opens = [m.start() for m in re.finditer(r"<script\b[^>]*>", page)]
if len(opens) != 1:
    errors.append("expected exactly one <script> tag, found %d" % len(opens))
body = ""
if opens:
    start = page.index(">", opens[0]) + 1
    end = page.find("</script>", start)
    if end < 0:
        errors.append("no '</script>' end tag after <script>")
    else:
        body = page[start:end]
if body:
    fd, js = tempfile.mkstemp(suffix=".js")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(body)
    node = shutil.which("node")
    if not node:
        errors.append("node not found, cannot syntax-check the page script")
    else:
        r = subprocess.run([node, "--check", js], capture_output=True, text=True)
        if r.returncode != 0:
            errors.append("node --check failed:" + BS + "n" + (r.stderr or r.stdout))
    os.unlink(js)
if "__TOKEN__" not in page:
    errors.append("PAGE_HTML has no __TOKEN__ placeholder")
if errors:
    print("SETUP PAGE CHECK FAILED: " + path)
    for e in errors:
        print("  - " + e)
    sys.exit(1)
print("SETUP PAGE CHECK OK: %s (script %d chars, node --check passed)" % (path, len(body)))
