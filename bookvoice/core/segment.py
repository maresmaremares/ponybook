"""Split chapter paragraphs into TTS-sized dialogue/narration segments.

Offsets (para, start, end) always point into the original paragraph string,
so the UI can tag and highlight the exact source text.
"""

import re

from .model import MAX_SEG_CHARS, Segment

OPEN_Q = "“"    # left double quotation mark
CLOSE_Q = "”"   # right double quotation mark
STRAIGHT_Q = '"'

# Quote styles the segmenter can track. "double" and "straight" are always
# active; "single" and "guillemet" activate when the book uses them as a
# dialogue style (see detect_quote_styles).
_STYLE_PAIRS = {
    "double": ("“", "”"),
    "straight": ('"', '"'),
    "single": ("‘", "’"),
    "guillemet": ("«", "»"),
}

_ABBREV = {
    "mr", "mrs", "ms", "dr", "st", "prof", "sr", "jr", "vs", "etc", "no",
    "gen", "col", "sgt", "capt", "lt", "cmdr", "maj", "rev", "hon", "esq",
    "e.g", "i.e", "a.m", "p.m",
}

_SENT_END = re.compile(r'[.!?…]+["’”)\]]*\s+')


def detect_quote_styles(paragraphs: list[str]) -> list[str]:
    """Return the active quote styles for this book.

    "double" and "straight" are always tracked together (books mix them, and
    straight quotes never appear as apostrophes). "single" activates only when
    ‘…’ is a primary dialogue style (British typography), because ’ doubles as
    the apostrophe. "guillemet" activates when «…» appears at all.
    """
    text = "\n".join(paragraphs)
    styles = ["double", "straight"]
    doubles = text.count("“") + text.count('"')
    single_opens = len(re.findall(r"(?:^|[\s(\[—–-])‘", text, re.MULTILINE))
    if single_opens >= 5 and single_opens > doubles:
        styles.append("single")
    if text.count("«") >= 2:
        styles.append("guillemet")
    return styles


def detect_quote_style(paragraphs: list[str]) -> list[str]:
    """Backward-compatible alias for detect_quote_styles."""
    return detect_quote_styles(paragraphs)


def _norm_styles(style) -> list[str]:
    """Accept the legacy "curly"/"straight" strings and new style lists."""
    if style is None:
        return ["double", "straight"]
    if isinstance(style, str):
        return ["double", "straight"]  # legacy books: track both, strictly better
    return [s for s in style if s in _STYLE_PAIRS] or ["double", "straight"]


def _opener_ok(text: str, i: int, ch: str) -> bool:
    """A ‘ only opens dialogue after a boundary (guards rare leading apostrophes)."""
    if ch != "‘":
        return True
    return i == 0 or not text[i - 1].isalnum()


def _closer_ok(text: str, i: int, ch: str) -> bool:
    """A ’ between two letters is an apostrophe (don’t), not a closer."""
    if ch != "’":
        return True
    prev_a = i > 0 and text[i - 1].isalnum()
    next_a = i + 1 < len(text) and text[i + 1].isalnum()
    return not (prev_a and next_a)


def _quote_runs(text: str, style, dialogue_open: bool):
    """Split one paragraph into (kind, start, end) runs.

    Tracks every active quote style at once; the closer must match the pair
    that opened the current dialogue run. Returns (runs, dialogue_open_at_end).
    """
    styles = _norm_styles(style)
    openers = {_STYLE_PAIRS[s][0]: _STYLE_PAIRS[s][1] for s in styles}
    # Author typo/style: a closer seen while OUTSIDE dialogue can only be an
    # opener used backwards (”Pffft really?” happens in the wild). In a clean
    # book a closer never appears outside dialogue, so this costs nothing.
    if "double" in styles:
        openers.setdefault("”", "”")
    if "guillemet" in styles:
        openers.setdefault("»", "»")
    runs = []
    n = len(text)
    in_d = False
    closer = None
    i = 0
    run_start = 0

    # The multi-paragraph speech convention: the previous paragraph left a
    # quote open, and this paragraph re-opens with a quote mark that does
    # not close anything.
    stripped = text.lstrip()
    if dialogue_open and stripped[:1] in openers:
        in_d = True
        closer = openers[stripped[0]]
        i = (len(text) - len(stripped)) + 1  # the re-opening quote stays inside the run

    while i < n:
        ch = text[i]
        if not in_d:
            if ch in openers and _opener_ok(text, i, ch):
                runs.append(("narration", run_start, i))
                run_start = i  # the opening quote belongs to the dialogue run
                in_d = True
                closer = openers[ch]
        else:
            if ch == closer and _closer_ok(text, i, ch):
                runs.append(("dialogue", run_start, i + 1))
                run_start = i + 1
                in_d = False
                closer = None
        i += 1
    runs.append(("dialogue" if in_d else "narration", run_start, n))
    return [r for r in runs if text[r[1]:r[2]].strip()], in_d


def _sentence_spans(text: str, base: int):
    """Split a run into sentence (start, end) spans, absolute offsets."""
    spans = []
    last = 0
    for m in _SENT_END.finditer(text):
        end = m.end()
        # Abbreviation guard: look at the word before the period.
        head = text[last:m.start() + 1]
        w = re.search(r"([A-Za-z][A-Za-z.]*)\.$", head.rstrip())
        if w and w.group(1).lower().rstrip(".") in _ABBREV:
            continue
        spans.append((last, end))
        last = end
    if last < len(text):
        spans.append((last, len(text)))
    return [(base + a, base + b) for a, b in spans if text[a:b].strip()]


def _split_long(text: str, a: int, b: int):
    """Split an over-long span at the last comma/semicolon/dash before the cap."""
    out = []
    while b - a > MAX_SEG_CHARS:
        window = text[a:a + MAX_SEG_CHARS]
        cut = max(window.rfind(", "), window.rfind("; "), window.rfind(" — "),
                  window.rfind("—"), window.rfind(" - "))
        if cut < 40:  # no good break point; cut at the last space
            cut = window.rfind(" ")
        if cut < 40:
            cut = MAX_SEG_CHARS
        out.append((a, a + cut + 1))
        a = a + cut + 1
        while a < b and text[a] == " ":
            a += 1
    if a < b:
        out.append((a, b))
    return out


def segment_paragraph(text: str, para_idx: int, style: str, dialogue_open: bool,
                      next_i: int):
    """Segment one paragraph. Returns (segments, dialogue_open, next_i)."""
    segs: list[Segment] = []
    runs, dialogue_open = _quote_runs(text, style, dialogue_open)
    for kind, a, b in runs:
        spans = _sentence_spans(text[a:b], a)
        # Greedy merge up to the cap.
        merged = []
        for s, e in spans:
            if merged and (e - merged[-1][0]) <= MAX_SEG_CHARS:
                merged[-1] = (merged[-1][0], e)
            else:
                merged.append((s, e))
        for s, e in merged:
            for s2, e2 in _split_long(text, s, e):
                piece = text[s2:e2].strip()
                if not piece or not re.search(r"[A-Za-z0-9]", piece):
                    continue
                # Tighten offsets to the stripped text.
                lead = len(text[s2:e2]) - len(text[s2:e2].lstrip())
                segs.append(Segment(next_i, para_idx, s2 + lead,
                                    s2 + lead + len(piece), kind, piece))
                next_i += 1
    return segs, dialogue_open, next_i


def segment_chapter(paragraphs: list[str], style=None) -> list[Segment]:
    if style is None:
        style = detect_quote_styles(paragraphs)
    segs: list[Segment] = []
    dialogue_open = False
    next_i = 0
    for pi, p in enumerate(paragraphs):
        new, dialogue_open, next_i = segment_paragraph(p, pi, style, dialogue_open, next_i)
        segs.extend(new)
    return segs
