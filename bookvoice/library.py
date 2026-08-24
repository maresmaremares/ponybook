"""Book library on disk: import, load, position, cache pruning."""

import hashlib
import json
import logging
import time
from pathlib import Path

from . import config
from .core.model import SEG_VERSION, ChapterDoc, Segment
from .core.segment import detect_quote_styles, segment_chapter
from .ingest import ingest

log = logging.getLogger("bookvoice.library")


def book_dir(cfg: dict, book_id: str) -> Path:
    return config.library_dir(cfg) / book_id


def _write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(path)


def import_book(cfg: dict, source: str) -> str:
    """Ingest, segment, and store a book. Returns the book id."""
    workdir = config.DATA_DIR / "downloads"
    workdir.mkdir(parents=True, exist_ok=True)
    source_type, title, author, chapters = ingest(source, workdir)
    if not chapters:
        raise ValueError("the book has no readable text")
    book_id = hashlib.sha1((str(source) + "\x1f" + title).encode()).hexdigest()[:12]
    bdir = book_dir(cfg, book_id)

    style = detect_quote_styles([p for _, paras in chapters for p in paras[:200]])
    meta_chapters = []
    for idx, (ch_title, paras) in enumerate(chapters):
        segs = segment_chapter(paras, style)
        _write_json(bdir / "chapters" / ("ch%04d.json" % idx), {
            "title": ch_title, "paragraphs": paras,
            "segments": [s.to_json() for s in segs],
        })
        meta_chapters.append({"idx": idx, "title": ch_title, "n_segments": len(segs)})
    _write_json(bdir / "book.json", {
        "version": 1, "id": book_id, "title": title, "author": author,
        "source_type": source_type, "source": str(source),
        "imported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "seg_version": SEG_VERSION, "quote_style": style,
        "chapters": meta_chapters,
    })
    (bdir / "cache").mkdir(exist_ok=True)

    # Track recents in the config.
    recents = [book_id] + [b for b in cfg.get("recent_books", []) if b != book_id]
    cfg["recent_books"] = recents[:20]
    config.save(cfg)
    log.info("imported %r as %s (%d chapters)", title, book_id, len(meta_chapters))
    return book_id


def load_book(cfg: dict, book_id: str) -> dict:
    data = json.loads((book_dir(cfg, book_id) / "book.json").read_text())
    if data.get("seg_version") != SEG_VERSION:
        data = _resegment_book(cfg, data)
    return data


def _resegment_book(cfg: dict, data: dict) -> dict:
    """Re-run the segmenter over a book imported with an older version.

    Annotations whose content hash changes invalidate themselves; wav cache
    entries are keyed by text and survive where the text did not change.
    """
    bdir = book_dir(cfg, data["id"])
    docs = []
    for meta in data.get("chapters", []):
        path = bdir / "chapters" / ("ch%04d.json" % meta["idx"])
        try:
            docs.append((meta, path, json.loads(path.read_text())))
        except (OSError, ValueError):
            log.warning("resegment: cannot read %s", path)
            return data
    styles = detect_quote_styles(
        [p for _, _, ch in docs for p in ch["paragraphs"][:200]])
    for meta, path, ch in docs:
        segs = segment_chapter(ch["paragraphs"], styles)
        _write_json(path, {"title": ch["title"], "paragraphs": ch["paragraphs"],
                           "segments": [s.to_json() for s in segs]})
        meta["n_segments"] = len(segs)
    data["seg_version"] = SEG_VERSION
    data["quote_style"] = styles
    _write_json(bdir / "book.json", data)
    log.info("resegmented %r with styles %s", data.get("title"), styles)
    return data


def list_books(cfg: dict) -> list[dict]:
    out = []
    for bid in cfg.get("recent_books", []):
        try:
            out.append(load_book(cfg, bid))
        except (OSError, ValueError):
            continue
    return out


def load_chapter(cfg: dict, book_id: str, idx: int) -> ChapterDoc:
    data = json.loads(
        (book_dir(cfg, book_id) / "chapters" / ("ch%04d.json" % idx)).read_text())
    return ChapterDoc(idx=idx, title=data["title"],
                      paragraphs=data["paragraphs"],
                      segments=[Segment.from_json(d) for d in data["segments"]])


def annotation_path(cfg: dict, book_id: str, idx: int) -> Path:
    return book_dir(cfg, book_id) / "annotations" / ("ch%04d.json" % idx)


def invalidate_annotations(cfg: dict, book_id: str):
    """Blank every annotation cache file for the book (overwrite, never delete)."""
    for p in (book_dir(cfg, book_id) / "annotations").glob("ch*.json"):
        try:
            p.write_text("{}")
        except OSError:
            log.warning("cannot invalidate %s", p)


def casting_path(cfg: dict, book_id: str) -> Path:
    return book_dir(cfg, book_id) / "casting.json"


def cache_dir(cfg: dict, book_id: str) -> Path:
    return book_dir(cfg, book_id) / "cache"


def load_directive(cfg: dict, book_id: str) -> str:
    """The user's free-text delivery direction for this book."""
    try:
        return (book_dir(cfg, book_id) / "delivery.txt").read_text().strip()
    except OSError:
        return ""


def save_directive(cfg: dict, book_id: str, text: str):
    (book_dir(cfg, book_id) / "delivery.txt").write_text((text or "").strip())


# ---- position ---------------------------------------------------------------
def load_position(cfg: dict, book_id: str) -> dict:
    try:
        return json.loads((book_dir(cfg, book_id) / "position.json").read_text())
    except (OSError, ValueError):
        return {"chapter": 0, "segment": 0, "volume": 1.0}


def save_position(cfg: dict, book_id: str, chapter: int, segment: int, volume: float):
    _write_json(book_dir(cfg, book_id) / "position.json", {
        "chapter": chapter, "segment": segment, "volume": volume,
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })


# ---- reading progress (the "furthest naturally read" high-water mark) --------
def load_progress(cfg: dict, book_id: str) -> dict:
    """{"furthest": {"chapter": c, "segment": s}} — the last segment such
    that everything before it was actually listened to. Missing = unset."""
    try:
        return json.loads((book_dir(cfg, book_id) / "progress.json").read_text())
    except (OSError, ValueError):
        return {}


def save_progress(cfg: dict, book_id: str, chapter: int, segment: int):
    _write_json(book_dir(cfg, book_id) / "progress.json", {
        "furthest": {"chapter": chapter, "segment": segment},
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })


def _linear(book: dict, ch: int, seg: int) -> int:
    """Flatten (chapter, segment) to a single reading-order index."""
    total = 0
    for meta in book["chapters"]:
        if meta["idx"] < ch:
            total += meta["n_segments"]
    return total + seg


def advance_furthest(cfg: dict, book_id: str, book: dict,
                     ch: int, seg: int) -> dict | None:
    """A segment finished playing naturally. Move the high-water mark only
    when it is contiguous with what was already read: the next segment in
    reading order (or a re-listen at/before the mark, which is a no-op).
    A click-ahead leaves a gap and never advances the mark. Returns the new
    furthest when it moved, else None."""
    prog = load_progress(cfg, book_id)
    f = prog.get("furthest")
    if f is None:
        # First ever playback: the mark starts wherever reading started.
        save_progress(cfg, book_id, ch, seg)
        return {"chapter": ch, "segment": seg}
    lin_f = _linear(book, f["chapter"], f["segment"])
    lin_p = _linear(book, ch, seg)
    if lin_p <= lin_f:
        return None  # re-listen of read material
    if lin_p == lin_f + 1:
        save_progress(cfg, book_id, ch, seg)
        return {"chapter": ch, "segment": seg}
    return None  # gap: the user clicked ahead — do not move the mark


def next_after_furthest(cfg: dict, book_id: str, book: dict) -> dict | None:
    """The first unread position (furthest + 1), clamped to the book."""
    f = load_progress(cfg, book_id).get("furthest")
    if f is None:
        return None
    ch, seg = f["chapter"], f["segment"] + 1
    metas = {m["idx"]: m["n_segments"] for m in book["chapters"]}
    while ch in metas and seg >= metas[ch]:
        ch, seg = ch + 1, 0
    if ch not in metas:
        last = book["chapters"][-1]
        return {"chapter": last["idx"], "segment": max(0, last["n_segments"] - 1)}
    return {"chapter": ch, "segment": seg}


# ---- cache pruning -------------------------------------------------------------
def prune_cache(cfg: dict):
    """Keep the total wav cache across all books under the configured cap."""
    cap = cfg.get("cache_cap_mb", 4096) * 1024 * 1024
    files = []
    for d in config.library_dir(cfg).glob("*/cache/*.wav"):
        try:
            st = d.stat()
            files.append((st.st_mtime, st.st_size, d))
        except OSError:
            continue
    total = sum(sz for _, sz, _ in files)
    if total <= cap:
        return
    files.sort()  # oldest first
    for _, sz, path in files:
        try:
            path.unlink()
            total -= sz
        except OSError:
            continue
        if total <= cap:
            break
    log.info("cache pruned to %.1f MB", total / 1e6)
