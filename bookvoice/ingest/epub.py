"""Parse an epub with the stdlib only (zipfile + ElementTree + html.parser)."""

import posixpath
import re
import zipfile
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

_BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li",
               "blockquote", "tr", "dt", "dd", "pre", "section", "article"}
_SKIP_TAGS = {"script", "style", "head", "title"}


class _TextExtract(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.paragraphs: list[str] = []
        self.heading: str | None = None
        self._buf: list[str] = []
        self._skip = 0
        self._in_heading = 0
        self._head_buf: list[str] = []

    def _flush(self):
        text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        self._buf = []
        if text:
            self.paragraphs.append(text)

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self._flush()
            if tag in ("h1", "h2", "h3") and self.heading is None:
                self._in_heading += 1
        elif tag == "br":
            self._flush()

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS:
            if tag in ("h1", "h2", "h3") and self._in_heading:
                self._in_heading -= 1
                head = re.sub(r"\s+", " ", "".join(self._head_buf)).strip()
                if head and self.heading is None:
                    self.heading = head
                self._head_buf = []
            self._flush()

    def handle_data(self, data):
        if self._skip:
            return
        self._buf.append(data)
        if self._in_heading:
            self._head_buf.append(data)


def _first_text(root, path, ns) -> str:
    el = root.find(path, ns)
    return (el.text or "").strip() if el is not None else ""


def parse_epub(path):
    """Returns (title, author, chapters) where chapters = [(title, [paragraphs])]."""
    with zipfile.ZipFile(path) as z:
        cont = ET.fromstring(z.read("META-INF/container.xml"))
        ns_c = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
        opf_path = cont.find(".//c:rootfile", ns_c).attrib["full-path"]
        opf_dir = posixpath.dirname(opf_path)
        opf = ET.fromstring(z.read(opf_path))
        ns = {"opf": "http://www.idpf.org/2007/opf",
              "dc": "http://purl.org/dc/elements/1.1/"}
        title = _first_text(opf, ".//dc:title", ns) or posixpath.basename(str(path))
        author = _first_text(opf, ".//dc:creator", ns)
        manifest = {i.attrib["id"]: i.attrib["href"]
                    for i in opf.findall(".//opf:manifest/opf:item", ns)}
        spine = [r.attrib["idref"]
                 for r in opf.findall(".//opf:spine/opf:itemref", ns)]

        raw = []
        for idref in spine:
            href = manifest.get(idref)
            if not href:
                continue
            full = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href
            try:
                data = z.read(full)
            except KeyError:
                continue
            ex = _TextExtract()
            try:
                ex.feed(data.decode("utf-8", errors="replace"))
            except Exception:  # noqa: BLE001 - tolerate broken xhtml
                continue
            ex._flush()
            raw.append((ex.heading, ex.paragraphs))

    # Merge tiny spine items (cover/title pages) into the next document.
    chapters = []
    carry: list[str] = []
    carry_head = None
    for head, paras in raw:
        total = sum(len(p) for p in paras)
        if total < 200:
            carry.extend(paras)
            carry_head = carry_head or head
            continue
        chapters.append((head or carry_head, carry + paras))
        carry, carry_head = [], None
    if carry:
        chapters.append((carry_head, carry))
    out = []
    for n, (head, paras) in enumerate(chapters, 1):
        out.append((head or "Section %d" % n, paras))
    return title, author, out
