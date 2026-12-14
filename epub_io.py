"""epub_io.py - EPUB reading and TTS-friendly EPUB writing for Novel Polisher (stdlib only)."""
import html
import posixpath
import re
import uuid
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser

SCENE_BREAK = "[[SCENE_BREAK]]"
SCENE_SEP = "\n\n" + SCENE_BREAK + "\n\n"

# Generic site / MTL clutter (no novel-specific names). Extra patterns can be passed in from prompts.json.
DEFAULT_CLUTTER = [
    r"^\(?\s*end of (this )?chapter\s*\)?\.?$",
    r"^\(?\s*this chapter is over\s*\)?\.?$",
    r"^\(?\s*to be continued\.*\s*\)?$",
    r"mtlnovel",
    r"novelfull|novelbin|wuxiaworld|webnovel\.com|lightnovelpub|readlightnovel|boxnovel|novelupdates",
    r"^please (bookmark|remember|support|read|visit)\b",
    r"^(read|find) (the )?(latest|newest|more) chapters? (at|on)\b",
    r"^(previous|next) chapter$",
    r"^(table of contents|toc)$",
    r"^translator[:'s ]",
    r"^editor[:'s ]",
    r"^tl ?note[:s]",
    r"^chapter (list|index)$",
]

SCENE_LINE_RE = re.compile(r"^[\s\*\-_=~#·•◇◆○●□■☆★※♦♢+oO0x×]{3,}$")
CHAPTER_RE = re.compile(r"^\s*(chapter|ch\.?|episode|part)\s*([0-9０-９一二三四五六七八九十百千零〇]+)\b|^\s*第\s*[0-9一二三四五六七八九十百千零〇]+\s*[章节回]", re.I)
FRONT_NAME_RE = re.compile(r"(cover|title|toc|nav|contents|copyright|colophon|front|dedication|acknowledg|about|info|jacket)", re.I)
SYNOPSIS_RE = re.compile(r"\b(synopsis|description|introduction|summary|blurb|intro)\b", re.I)

BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "section", "article",
              "tr", "pre", "dd", "dt", "figcaption", "header", "footer", "aside", "center", "table"}
SKIP_TAGS = {"script", "style", "head", "title", "nav", "svg", "math"}


def _local(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def norm(s):
    s = html.unescape(s or "").lower()
    s = re.sub(r"[\W_]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []  # (kind, text) kind: 'h' heading, 'p' paragraph, 'hr' scene break
        self.buf = []
        self.skip = 0
        self.heading = 0

    def _flush(self):
        t = re.sub(r"[ \t\r\f\v\u00a0\u3000]+", " ", "".join(self.buf)).strip()
        self.buf = []
        if t:
            for line in [x.strip() for x in t.split("\n")]:
                if line:
                    self.blocks.append(("h" if self.heading else "p", line))

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in SKIP_TAGS:
            self.skip += 1
            return
        if tag == "hr":
            self._flush()
            self.blocks.append(("hr", ""))
            return
        if tag == "br":
            self.buf.append("\n")
            return
        if tag in BLOCK_TAGS:
            self._flush()
            if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                self.heading += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() in SKIP_TAGS:
            self.skip = max(0, self.skip - 1)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
            return
        if tag in BLOCK_TAGS:
            self._flush()
            if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                self.heading = max(0, self.heading - 1)

    def handle_data(self, data):
        if not self.skip:
            self.buf.append(data)

    def close(self):
        super().close()
        self._flush()


def extract_blocks(markup):
    p = _TextExtractor()
    try:
        p.feed(markup)
        p.close()
    except Exception:
        p._flush()
    return p.blocks


def _compile_clutter(extra=None):
    pats = list(DEFAULT_CLUTTER) + list(extra or [])
    out = []
    for x in pats:
        try:
            out.append(re.compile(x, re.I))
        except re.error:
            pass
    return out


def is_scene_line(t):
    t = (t or "").strip()
    return bool(t) and bool(SCENE_LINE_RE.match(t)) and bool(re.search(r"[\*\-_=~#·•◇◆○●□■☆★※♦♢+×]", t))


def bare_title(title):
    """'Chapter 12: The Return' -> 'The Return' (empty when only a label)."""
    t = html.unescape(title or "").strip()
    t = re.sub(r"^\s*(chapter|ch\.?|episode)\s*[0-9０-９]+\s*[:：.\-–—]*\s*", "", t, flags=re.I)
    t = re.sub(r"^\s*第\s*[0-9一二三四五六七八九十百千零〇]+\s*[章节回]\s*[:：.\-–—]*\s*", "", t)
    return t.strip(" :-–—")


def clean_chapter(blocks, book_title, clutter):
    """Return (title, paragraphs) with repeated titles, clutter and scene markers cleaned."""
    title = ""
    for kind, text in blocks:
        if kind == "h" and text.strip():
            title = text.strip()
            break
    if not title:
        for kind, text in blocks[:4]:
            if kind == "p" and CHAPTER_RE.match(text) and len(text) < 160:
                title = text.strip()
                break
    nt, nb, nbare = norm(title), norm(book_title), norm(bare_title(title))
    paras = []
    lead = True
    for kind, text in blocks:
        if kind == "hr":
            if paras and paras[-1] != SCENE_BREAK:
                paras.append(SCENE_BREAK)
            continue
        t = text.strip()
        if not t:
            continue
        n = norm(t)
        if any(c.search(t) for c in clutter):
            continue
        if lead:
            # strip repeated book title / chapter title / chapter labels at the top
            if (n and (n == nt or n == nb or (nbare and n == nbare) or (nt and n in nt and len(n) > 3)
                       or (CHAPTER_RE.match(t) and len(t) < 160))) or kind == "h":
                continue
            lead = False
        if is_scene_line(t):
            if paras and paras[-1] != SCENE_BREAK:
                paras.append(SCENE_BREAK)
            continue
        paras.append(t)
    while paras and paras[-1] == SCENE_BREAK:
        paras.pop()
    while paras and paras[0] == SCENE_BREAK:
        paras.pop(0)
    # trailing repeated title lines
    while paras and norm(paras[-1]) in (nt, nb) and norm(paras[-1]):
        paras.pop()
    return title, paras


def _split_multi(blocks):
    """Split one document into several chapters when it has 2+ chapter-like headings."""
    idx = [i for i, (k, t) in enumerate(blocks) if k == "h" and CHAPTER_RE.match(t)]
    if len(idx) < 2:
        return [blocks]
    parts = []
    if idx[0] > 0:
        parts.append(blocks[:idx[0]])
    for a, b in zip(idx, idx[1:] + [len(blocks)]):
        parts.append(blocks[a:b])
    return parts


def text_words(s):
    return len(re.findall(r"\S+", s or ""))


def read_epub(path, extra_clutter=None):
    """Read an EPUB -> dict(title, author, language, description, synopsis, chapters=[{title, text, words, source}])."""
    clutter = _compile_clutter(extra_clutter)
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        opf = None
        if "META-INF/container.xml" in names:
            try:
                root = ET.fromstring(z.read("META-INF/container.xml"))
                for el in root.iter():
                    if _local(el.tag) == "rootfile" and el.get("full-path"):
                        opf = el.get("full-path")
                        break
            except ET.ParseError:
                opf = None
        if not opf or opf not in names:
            opfs = [n for n in names if n.lower().endswith(".opf")]
            opf = opfs[0] if opfs else None
        meta = {"title": "", "author": "", "language": "en", "description": ""}
        docs = []
        if opf:
            base = posixpath.dirname(opf)
            root = ET.fromstring(z.read(opf))
            manifest, spine = {}, []
            for el in root.iter():
                ln = _local(el.tag)
                if ln == "title" and not meta["title"] and (el.text or "").strip():
                    meta["title"] = el.text.strip()
                elif ln == "creator" and not meta["author"] and (el.text or "").strip():
                    meta["author"] = el.text.strip()
                elif ln == "language" and (el.text or "").strip():
                    meta["language"] = el.text.strip()
                elif ln == "description" and not meta["description"] and (el.text or "").strip():
                    meta["description"] = el.text.strip()
                elif ln == "item":
                    manifest[el.get("id")] = (el.get("href") or "", el.get("media-type") or "", el.get("properties") or "")
                elif ln == "itemref":
                    spine.append(el.get("idref"))
            for idref in spine:
                href, mt, props = manifest.get(idref, ("", "", ""))
                if not href or "nav" in props.split():
                    continue
                if "html" not in mt and not href.lower().endswith((".xhtml", ".html", ".htm")):
                    continue
                full = posixpath.normpath(posixpath.join(base, href.split("#")[0])) if base else href.split("#")[0]
                full = re.sub(r"%20", " ", full)
                if full in names and full not in docs:
                    docs.append(full)
        if not docs:
            docs = sorted([n for n in names if n.lower().endswith((".xhtml", ".html", ".htm"))],
                          key=lambda s: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", s)])
        if meta["description"]:
            meta["description"] = " ".join(t for k, t in extract_blocks(meta["description"]) if t) or re.sub(r"<[^>]+>", " ", meta["description"]).strip()
        synopsis = ""
        chapters = []
        for d in docs:
            raw = z.read(d).decode("utf-8", "replace")
            for blocks in _split_multi(extract_blocks(raw)):
                title, paras = clean_chapter(blocks, meta["title"], clutter)
                text = "\n\n".join(paras)
                words = text_words(text)
                fname = posixpath.basename(d)
                head = " ".join(t for k, t in blocks[:3])
                looks_chapter = bool(CHAPTER_RE.match(title or "")) or bool(CHAPTER_RE.match(head))
                if not looks_chapter and (SYNOPSIS_RE.search(title or "") or SYNOPSIS_RE.search(fname)) and not chapters:
                    if words > 5 and not synopsis:
                        synopsis = text
                    continue
                if not looks_chapter and not chapters and (FRONT_NAME_RE.search(fname) or words < 40):
                    continue
                if words < 5:
                    continue
                chapters.append({"title": title, "text": text, "words": words, "source": d})
        if not synopsis and meta["description"]:
            synopsis = meta["description"]
        meta["synopsis"] = synopsis
        meta["chapters"] = chapters
        return meta


# ---------------------------------------------------------------- writer

def smart_quotes(s):
    s = s.replace("\u201e", "\u201c")
    out = []
    prev = " "
    for ch in s:
        if ch == '"':
            out.append("\u201c" if (prev.isspace() or prev in "([{\u2014\u2013-/") else "\u201d")
        elif ch == "'":
            out.append("\u2018" if (prev.isspace() or prev in "([{\u2014\u2013-/\u201c\"") else "\u2019")
        else:
            out.append(ch)
        prev = ch
    return "".join(out)


# Markdown emphasis left in polished text (*thoughts*, **stress**) -> real XHTML emphasis,
# so readers and text-to-speech never show or speak literal asterisks.
_MD_BOLD_ITALIC_RE = re.compile(r"\*\*\*(?!\s)([^*]+?)(?<!\s)\*\*\*")
_MD_BOLD_RE = re.compile(r"\*\*(?!\s)([^*]+?)(?<!\s)\*\*")
_MD_ITALIC_RE = re.compile(r"(?<![*\w])\*(?!\s)([^*]+?)(?<!\s)\*(?![*\w])")
_MD_STRAY_RE = re.compile(r"(?<!\s)\*+(?=\s|$)|(?:^|(?<=\s))\*+(?!\s)")


def markdown_emphasis(s):
    """Convert paired **bold** / *italic* (and ***both***) to <strong>/<em>; drop leftover stray asterisks.
    Asterisks spaced on both sides (as in multiplication, 3 * 4) and asterisks glued inside words are left alone."""
    s = _MD_BOLD_ITALIC_RE.sub(r"<strong><em>\1</em></strong>", s)
    s = _MD_BOLD_RE.sub(r"<strong>\1</strong>", s)
    s = _MD_ITALIC_RE.sub(r"<em>\1</em>", s)
    return _MD_STRAY_RE.sub("", s)


def text_to_xhtml_body(text):
    parts = []
    for para in re.split(r"\n\s*\n", (text or "").strip()):
        p = para.strip()
        if not p:
            continue
        if p == SCENE_BREAK or is_scene_line(p):
            if parts and parts[-1] != '<div class="scene-break"></div>':
                parts.append('<div class="scene-break"></div>')
            continue
        p = re.sub(r"\s*\n\s*", " ", p)
        parts.append("<p>" + markdown_emphasis(html.escape(smart_quotes(p), quote=False)) + "</p>")
    while parts and parts[-1] == '<div class="scene-break"></div>':
        parts.pop()
    return "\n".join(parts)


CSS = """body { font-family: Georgia, serif; line-height: 1.5; margin: 0 4%; }
h1 { font-size: 1.4em; margin: 1.5em 0 1em 0; text-align: left; }
p { margin: 0 0 0.8em 0; text-indent: 0; }
div.scene-break { height: 2.5em; margin: 0; padding: 0; border: none; }
"""


def _page(title, body, lang):
    return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="%s" xml:lang="%s">\n'
            '<head><meta charset="utf-8"/><title>%s</title><link rel="stylesheet" type="text/css" href="style.css"/></head>\n'
            '<body>\n<h1>%s</h1>\n%s\n</body>\n</html>\n') % (html.escape(lang), html.escape(lang), html.escape(title),
                                                             html.escape(smart_quotes(title), quote=False), body)


def chapter_heading(num, title):
    t = bare_title(title)
    return ("Chapter %d: %s" % (num, t)) if t else ("Chapter %d" % num)


def write_epub(out_path, book_title, chapters, author="", language="en", synopsis=None, uid=None):
    """chapters: list of dicts {num, title, text}. Writes a valid EPUB 3 (with NCX) to out_path."""
    uid = uid or ("urn:uuid:" + str(uuid.uuid4()))
    lang = language or "en"
    items = []  # (id, href, title, xhtml)
    if synopsis and synopsis.strip():
        items.append(("synopsis", "synopsis.xhtml", "Synopsis", _page("Synopsis", text_to_xhtml_body(synopsis), lang)))
    for i, ch in enumerate(chapters, 1):
        head = chapter_heading(int(ch.get("num") or i), ch.get("title") or "")
        items.append(("ch%05d" % i, "ch%05d.xhtml" % i, head, _page(head, text_to_xhtml_body(ch.get("text") or ""), lang)))
    esc = lambda s: html.escape(s or "", quote=True)
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
                '<item id="css" href="style.css" media-type="text/css"/>']
    manifest += ['<item id="%s" href="%s" media-type="application/xhtml+xml"/>' % (a, b) for a, b, _t, _x in items]
    spine = ['<itemref idref="%s"/>' % a for a, _b, _t, _x in items]
    opf = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="%s">\n'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
           '<dc:identifier id="bookid">%s</dc:identifier>\n<dc:title>%s</dc:title>\n<dc:language>%s</dc:language>\n'
           '%s<meta property="dcterms:modified">%s</meta>\n</metadata>\n'
           '<manifest>\n%s\n</manifest>\n<spine toc="ncx">\n%s\n</spine>\n</package>\n') % (
        esc(lang), esc(uid), esc(book_title), esc(lang),
        ('<dc:creator>%s</dc:creator>\n' % esc(author)) if author else "", modified, "\n".join(manifest), "\n".join(spine))
    navpoints = []
    for n, (a, b, t, _x) in enumerate(items, 1):
        navpoints.append('<navPoint id="np%d" playOrder="%d"><navLabel><text>%s</text></navLabel><content src="%s"/></navPoint>'
                         % (n, n, esc(t), b))
    ncx = ('<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
           '<head><meta name="dtb:uid" content="%s"/><meta name="dtb:depth" content="1"/>'
           '<meta name="dtb:totalPageCount" content="0"/><meta name="dtb:maxPageNumber" content="0"/></head>\n'
           '<docTitle><text>%s</text></docTitle>\n<navMap>\n%s\n</navMap>\n</ncx>\n') % (esc(uid), esc(book_title), "\n".join(navpoints))
    lis = "\n".join('<li><a href="%s">%s</a></li>' % (b, esc(t)) for a, b, t, _x in items)
    nav = ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
           '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="%s" xml:lang="%s">\n'
           '<head><meta charset="utf-8"/><title>Contents</title><link rel="stylesheet" type="text/css" href="style.css"/></head>\n'
           '<body>\n<nav epub:type="toc" id="toc"><h1>Contents</h1>\n<ol>\n%s\n</ol>\n</nav>\n</body>\n</html>\n') % (esc(lang), esc(lang), lis)
    container = ('<?xml version="1.0" encoding="utf-8"?>\n'
                 '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
                 '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>\n</container>\n')
    tmp = out_path + ".tmp"
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        def put(name, data):
            z.writestr(name, data.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        put("META-INF/container.xml", container)
        put("OEBPS/content.opf", opf)
        put("OEBPS/toc.ncx", ncx)
        put("OEBPS/nav.xhtml", nav)
        put("OEBPS/style.css", CSS)
        for a, b, t, x in items:
            put("OEBPS/" + b, x)
    import os
    for i in range(12):
        try:
            os.replace(tmp, out_path)
            break
        except OSError:
            if i == 11:
                raise
            import time
            time.sleep(0.1 * (i + 1))
    return out_path


def split_volumes(chapters, per_volume):
    """Split a list of chapter dicts into volumes of per_volume chapters -> [(vol_no, first_num, last_num, chapters)]."""
    per = max(1, int(per_volume or 0)) if per_volume else len(chapters) or 1
    vols = []
    for v, i in enumerate(range(0, len(chapters), per), 1):
        part = chapters[i:i + per]
        vols.append((v, int(part[0]["num"]), int(part[-1]["num"]), part))
    return vols
