"""Parse a pdf via the pdftotext tool. Extraction is best-effort."""

import re
import subprocess
from collections import Counter
from pathlib import Path


def parse_pdf(path):
    out = subprocess.run(["pdftotext", "-enc", "UTF-8", str(path), "-"],
                         capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise RuntimeError("pdftotext failed: " + out.stderr[:200])
    pages = out.stdout.split("\f")

    # Drop headers/footers: identical lines that repeat on >30% of pages.
    counts = Counter()
    for pg in pages:
        for ln in {l.strip() for l in pg.splitlines() if l.strip()}:
            counts[ln] += 1
    repeated = {ln for ln, c in counts.items()
                if c > max(3, 0.3 * len(pages)) and len(ln) < 80}

    body_lines = []
    for pg in pages:
        for ln in pg.splitlines():
            s = ln.strip()
            if s in repeated or re.fullmatch(r"[0-9ivxlc]+", s.lower()):
                continue
            body_lines.append(s)  # empty lines stay as paragraph separators

    # Rejoin hard-wrapped lines: a line that does not end a sentence joins the next.
    paras = []
    buf = ""
    for ln in body_lines:
        if not ln:
            if buf:
                paras.append(buf)
                buf = ""
            continue
        if buf and re.search(r'[.!?:"”’]$', buf):
            paras.append(buf)
            buf = ln
        elif buf:
            buf += " " + ln
        else:
            buf = ln
    if buf:
        paras.append(buf)
    title = Path(path).stem
    chapters = [(title, paras)] if paras else []
    return title, "", chapters
