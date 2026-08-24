"""Parse a plain-text book."""

import re
from pathlib import Path

_HEADING = re.compile(
    r"^\s*((chapter|part|book|act)\b[^\n]{0,60}|prologue\b[^\n]{0,40}"
    r"|epilogue\b[^\n]{0,40}|#{1,3}\s[^\n]+)\s*$",
    re.IGNORECASE)


def _paragraphs(block: str) -> list[str]:
    paras = []
    for chunk in re.split(r"\n\s*\n", block):
        text = re.sub(r"\s+", " ", chunk).strip()  # rejoin hard-wrapped lines
        if text:
            paras.append(text)
    return paras


def parse_txt(path):
    raw = Path(path).read_text(encoding="utf-8", errors="replace")
    title = Path(path).stem
    lines = raw.splitlines()
    marks = [i for i, ln in enumerate(lines) if _HEADING.match(ln)]
    chapters = []
    if len(marks) >= 2:
        if marks[0] > 0:
            head = _paragraphs("\n".join(lines[:marks[0]]))
            if head:
                chapters.append(("Front matter", head))
        for a, b in zip(marks, marks[1:] + [len(lines)]):
            heading = re.sub(r"\s+", " ", lines[a]).strip().lstrip("# ")
            paras = _paragraphs("\n".join(lines[a + 1:b]))
            if paras:
                chapters.append((heading, paras))
    else:
        paras = _paragraphs(raw)
        if len(paras) > 400:
            for n, i in enumerate(range(0, len(paras), 250), 1):
                chapters.append(("Part %d" % n, paras[i:i + 250]))
        else:
            chapters.append((title, paras))
    return title, "", chapters
