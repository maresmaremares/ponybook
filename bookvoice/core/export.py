"""Export a fully-rendered book as a chaptered m4b audiobook.

The export stitches the cached per-line wavs together (with the same base
gaps the player uses), encodes to AAC in an mp4/m4b container, and writes
chapter markers + title/author metadata, so the file plays properly in any
audiobook app. A manifest records the content hash (every line's render
spec, in order), so the export rebuilds only when audio actually changed
(re-annotation, delivery, casting, regenerations).
"""

import hashlib
import json
import logging
import struct
import subprocess
import time
import wave
from pathlib import Path

from .. import library
from .annotate import Annotator
from .casting import CastingStore
from .model import (EMOTION_IDS, STRENGTH_MAX, RenderSpec, canon_emotion)
from .synth import spec_key

log = logging.getLogger("bookvoice.export")

GAP_SEGMENT = 0.10
GAP_PARAGRAPH = 0.35
SAMPLE_RATE = 48000
BITRATE = "96k"


class ExportError(Exception):
    pass


def export_dir(cfg: dict, book_id: str) -> Path:
    return library.book_dir(cfg, book_id) / "export"


def manifest_path(cfg: dict, book_id: str) -> Path:
    return export_dir(cfg, book_id) / "manifest.json"


def load_manifest(cfg: dict, book_id: str) -> dict | None:
    try:
        m = json.loads(manifest_path(cfg, book_id).read_text())
        if (export_dir(cfg, book_id) / m["file"]).is_file():
            return m
    except (OSError, ValueError, KeyError):
        pass
    return None


def _safe_name(title: str) -> str:
    out = "".join(c if (c.isalnum() or c in " -_'") else "_" for c in title)
    return (out.strip() or "book") + ".m4b"


def _chapter_specs(cfg, book_id, ch_idx, casting, directive, model):
    """[(segment, spec), ...] for one chapter, or None when not annotated."""
    doc = library.load_chapter(cfg, book_id, ch_idx)
    anns = Annotator.load_cached(
        library.annotation_path(cfg, book_id, ch_idx),
        doc.segments, model, directive)
    if anns is None:
        return None
    out = []
    for seg in doc.segments:
        ann = anns[seg.i]
        vid, mult = casting.resolve(ann.speaker)
        strength = min(STRENGTH_MAX,
                       (ann.strength if ann.strength is not None else 1.0) * mult)
        out.append((seg, RenderSpec(seg.text, vid,
                                    EMOTION_IDS[canon_emotion(ann.emotion)],
                                    ann.energy, strength,
                                    cfg["audio_temperature"])))
    return out


def _gather(cfg: dict, book: dict):
    """(chapters, content_hash). chapters = [(title, [(seg, spec)])].
    Raises ExportError when any chapter still lacks annotations."""
    bid = book["id"]
    casting = CastingStore(library.casting_path(cfg, bid),
                           cfg["narrator_voice_id"], cfg["default_voice_id"])
    directive = library.load_directive(cfg, bid)
    model = cfg["llm"]["model"]
    chapters = []
    h = hashlib.sha1()
    h.update(("gaps:%s:%s" % (GAP_SEGMENT, GAP_PARAGRAPH)).encode())
    for meta in book["chapters"]:
        specs = _chapter_specs(cfg, bid, meta["idx"], casting, directive, model)
        if specs is None:
            raise ExportError("chapter %d not annotated yet" % (meta["idx"] + 1))
        for _, spec in specs:
            h.update(spec_key(spec).encode())
        chapters.append((meta["title"], specs))
    return chapters, h.hexdigest()


def content_hash(cfg: dict, book: dict) -> str | None:
    try:
        return _gather(cfg, book)[1]
    except (ExportError, OSError, ValueError, KeyError):
        return None


# ---- per-book progress stats (library UI) -----------------------------------
_stats_cache: dict[str, tuple[float, dict]] = {}
STATS_TTL = 15.0


def book_stats(cfg: dict, book: dict) -> dict:
    """Render/annotation/reading progress for one book. TTL-cached: it
    walks every chapter's annotations and stats every cached wav."""
    bid = book["id"]
    hit = _stats_cache.get(bid)
    if hit and time.monotonic() - hit[0] < STATS_TTL:
        return hit[1]
    casting = CastingStore(library.casting_path(cfg, bid),
                           cfg["narrator_voice_id"], cfg["default_voice_id"])
    directive = library.load_directive(cfg, bid)
    model = cfg["llm"]["model"]
    cache = library.cache_dir(cfg, bid)
    chapters = []
    total = annotated = rendered = 0
    seconds = 0.0
    for meta in book["chapters"]:
        n = meta["n_segments"]
        total += n
        row = {"idx": meta["idx"], "total": n, "annotated": False, "rendered": 0}
        try:
            specs = _chapter_specs(cfg, bid, meta["idx"], casting, directive,
                                   model)
        except (OSError, ValueError, KeyError):
            specs = None
        if specs is not None:
            row["annotated"] = True
            annotated += n
            for _, spec in specs:
                try:
                    st = (cache / (spec_key(spec) + ".wav")).stat()
                except OSError:
                    continue
                row["rendered"] += 1
                seconds += max(0, st.st_size - 44) / 96000.0  # 48k mono s16
            rendered += row["rendered"]
        chapters.append(row)
    furthest = library.load_progress(cfg, bid).get("furthest")
    read = 0
    if furthest is not None:
        read = library._linear(book, furthest["chapter"],
                               furthest["segment"]) + 1
    out = {
        "total_lines": total, "annotated_lines": annotated,
        "rendered_lines": rendered, "read_lines": min(read, total),
        "rendered_seconds": round(seconds, 1),
        "chapters_total": len(chapters),
        "chapters_annotated": sum(1 for c in chapters if c["annotated"]),
        "chapters_rendered": sum(1 for c in chapters
                                 if c["total"] and c["rendered"] >= c["total"]),
        "chapters": chapters,
    }
    _stats_cache[bid] = (time.monotonic(), out)
    return out


def status(cfg: dict, book: dict) -> dict:
    m = load_manifest(cfg, book["id"])
    if m is None:
        return {"state": "none"}
    out = {"state": "ready", "file": m["file"], "size": m.get("size"),
           "duration": m.get("duration"), "built_at": m.get("built_at")}
    ch = content_hash(cfg, book)
    if ch is not None and ch != m.get("content"):
        out["state"] = "stale"
    return out


def _wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate()


def _write_silence(path: Path, seconds: float):
    frames = int(SAMPLE_RATE * seconds)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(struct.pack("<%dh" % frames, *([0] * frames)))


def build(cfg: dict, book: dict, progress=lambda msg: None) -> Path:
    """Blocking build. Raises ExportError when audio is missing."""
    bid = book["id"]
    chapters, chash = _gather(cfg, book)
    cache = library.cache_dir(cfg, bid)

    # Every line must be rendered before an export makes sense.
    missing = 0
    for _, specs in chapters:
        for _, spec in specs:
            if not (cache / (spec_key(spec) + ".wav")).exists():
                missing += 1
    if missing:
        raise ExportError("%d lines still unrendered" % missing)

    edir = export_dir(cfg, bid)
    tmp = edir / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    gap_seg = tmp / "gap_seg.wav"
    gap_para = tmp / "gap_para.wav"
    _write_silence(gap_seg, GAP_SEGMENT)
    _write_silence(gap_para, GAP_PARAGRAPH)

    # Concat list + chapter marker times.
    lines = []
    marks = []  # (start_ms, title)
    t = 0.0
    for title, specs in chapters:
        marks.append((int(t * 1000), title))
        prev = None
        for seg, spec in specs:
            if prev is not None:
                gap = gap_para if seg.para != prev.para else gap_seg
                lines.append("file '%s'" % gap)
                t += GAP_PARAGRAPH if gap is gap_para else GAP_SEGMENT
            p = cache / (spec_key(spec) + ".wav")
            lines.append("file '%s'" % p)
            t += _wav_seconds(p)
            prev = seg
        lines.append("file '%s'" % gap_para)
        t += GAP_PARAGRAPH
    total = t

    (tmp / "list.txt").write_text("\n".join(lines) + "\n")
    def ff(v: str) -> str:  # FFMETADATA value escaping
        v = v.replace("\n", " ")
        for c in "\\=;#":
            v = v.replace(c, "\\" + c)
        return v

    meta = [";FFMETADATA1",
            "title=" + ff(book["title"]),
            "artist=" + ff(book.get("author") or "Ponybook"),
            "album=" + ff(book["title"]),
            "genre=Audiobook"]
    for k, (start, title) in enumerate(marks):
        end = marks[k + 1][0] if k + 1 < len(marks) else int(total * 1000)
        meta += ["[CHAPTER]", "TIMEBASE=1/1000", "START=%d" % start,
                 "END=%d" % end, "title=" + ff(title)]
    (tmp / "meta.txt").write_text("\n".join(meta) + "\n")

    out_name = _safe_name(book["title"])
    out_tmp = tmp / "out.m4b"
    cover = Path(__file__).parent.parent / "web" / "static" / "icon-512.png"
    progress("encoding %.1f h of audio" % (total / 3600))

    def run(with_cover: bool):
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
               "-f", "concat", "-safe", "0", "-i", str(tmp / "list.txt"),
               "-i", str(tmp / "meta.txt")]
        if with_cover:
            cmd += ["-i", str(cover)]
        cmd += ["-map_metadata", "1", "-map", "0:a"]
        if with_cover:
            cmd += ["-map", "2:v", "-c:v", "png",
                    "-disposition:v:0", "attached_pic"]
        cmd += ["-c:a", "aac", "-b:a", BITRATE, "-movflags", "+faststart",
                "-f", "mp4", str(out_tmp)]
        return subprocess.run(cmd, capture_output=True, text=True)

    r = run(with_cover=cover.is_file())
    if r.returncode != 0 and cover.is_file():
        log.warning("m4b cover embed failed, retrying plain: %s",
                    r.stderr[-400:])
        r = run(with_cover=False)
    if r.returncode != 0:
        raise ExportError("ffmpeg failed: %s" % r.stderr[-400:])

    final = edir / out_name
    out_tmp.replace(final)
    for junk in (tmp / "list.txt", tmp / "meta.txt", gap_seg, gap_para):
        try:
            junk.unlink()
        except OSError:
            pass
    m = {"version": 1, "content": chash, "file": out_name,
         "duration": round(total, 1), "size": final.stat().st_size,
         "built_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    mp = manifest_path(cfg, bid)
    mp.write_text(json.dumps(m, indent=2))
    log.info("exported %r -> %s (%.1f h, %.1f MB)", book["title"], final,
             total / 3600, m["size"] / 1e6)
    return final


def ensure(cfg: dict, book: dict, progress=lambda msg: None) -> bool:
    """Build when missing or stale; True when a build ran."""
    st = status(cfg, book)
    if st["state"] == "ready":
        return False
    build(cfg, book, progress)
    return True
