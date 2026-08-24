"""BookVoice web server: the desktop feature set over HTTP for your LAN.

The core pipeline (segmenter, annotator, casting, synth scheduler, library)
is shared with the desktop app. The browser replaces GTK and the GStreamer
player: it fetches one wav per segment and plays them in order; the server
prefetches ahead of the reported cursor into the same content-addressed
cache the desktop uses. Server-sent events push annotation and casting
updates live.

No auth: bind this to a trusted network only (home LAN or a VPN
such as Tailscale/WireGuard).
"""

import json
import logging
import queue
import subprocess
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse

from .. import config, library
from .idle import IdlePrerenderer
from ..core import export
from ..core.annotate import Annotator, LLMClient
from ..core.casting import CastingStore
from ..core.model import (EMOTION_IDS, NARRATOR, STRENGTH_MAX, Annotation,
                          RenderSpec, canon_emotion)
from ..core.synth import SynthScheduler, spec_key
from ..core.tts_client import TTSClient

log = logging.getLogger("bookvoice.web")

STATIC = Path(__file__).parent / "static"
PREVIEW_TEXT = "Well, this is the voice you picked for me. How do I sound?"

# Virtual-mic broadcast: a PipeWire/PulseAudio null sink plus a remapped
# source, so games and voice chats can select the audiobook as a
# microphone. The sink name is configurable ("mic_sink" in the config);
# the source is always "<sink>_mic".


class MicBroadcaster:
    """Plays segment wavs into the virtual mic sink on this box.

    One stream at a time: starting a new play kills the previous one, and
    stop() kills the current one (play() then returns done=False so the
    client replays the segment after unpause).
    """

    def __init__(self, sink: str = "ponybook_sink"):
        self.sink = sink
        self.source = sink + "_mic"
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._killed: set[int] = set()  # pids we terminated (paplay exits 0 on SIGTERM)

    def _pactl(self, *args) -> str:
        try:
            return subprocess.run(["pactl", *args], capture_output=True,
                                  text=True, timeout=5).stdout
        except (OSError, subprocess.TimeoutExpired) as e:
            raise HTTPException(500, "pactl unavailable: %s" % e) from e

    def ensure_sink(self):
        sinks = [line.split("\t")[1] for line in
                 self._pactl("list", "short", "sinks").splitlines()
                 if "\t" in line]
        if self.sink in sinks:
            return
        self._pactl("load-module", "module-null-sink",
                    "sink_name=%s" % self.sink,
                    "sink_properties=device.description=Ponybook-Broadcast")
        self._pactl("load-module", "module-remap-source",
                    "master=%s.monitor" % self.sink,
                    "source_name=%s" % self.source,
                    "source_properties=device.description=Ponybook-Virtual-Mic")
        log.info("created %s / %s", self.sink, self.source)

    def play(self, path: Path, volume: float = 1.0) -> bool:
        """Blocking. True = played to the end, False = interrupted."""
        self.ensure_sink()
        vol = max(0, min(98304, int(65536 * volume)))  # cap at 150%
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._killed.add(self._proc.pid)
                self._proc.terminate()
            try:
                proc = subprocess.Popen(
                    ["paplay", "-d", self.sink, "--volume", str(vol), str(path)])
            except OSError as e:
                raise HTTPException(500, "paplay: %s" % e) from e
            self._proc = proc
        rc = proc.wait()
        with self._lock:
            if self._proc is proc:
                self._proc = None
            killed = proc.pid in self._killed
            self._killed.discard(proc.pid)
        return rc == 0 and not killed

    def stop(self):
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._killed.add(self._proc.pid)
                self._proc.terminate()


class BookSession:
    """Server-side state for one open book (shared by every browser tab)."""

    def __init__(self, cfg: dict, book_id: str):
        self.cfg = cfg
        self.book_id = book_id
        self.book = library.load_book(cfg, book_id)
        self.tts = TTSClient(cfg["tts_url"])
        self.casting = CastingStore(library.casting_path(cfg, book_id),
                                    cfg["narrator_voice_id"],
                                    cfg["default_voice_id"])
        self.scheduler = SynthScheduler(self.tts,
                                        library.cache_dir(cfg, book_id),
                                        max_inflight=cfg["max_inflight"],
                                        prefetch=cfg["prefetch_segments"])
        self.scheduler.on_error = lambda m: self.broadcast(
            {"type": "error", "message": m})
        self.speakers: list[dict] = []
        self.directive = library.load_directive(cfg, book_id)
        llm_cfg = cfg["llm"]
        enabled = bool(llm_cfg["api_key"]) or "openai.com" not in llm_cfg["base_url"]
        self.llm = (LLMClient(llm_cfg["base_url"], llm_cfg["api_key"],
                              llm_cfg["model"]) if enabled else None)
        self.annotator = None
        if self.llm:
            self.annotator = Annotator(self.llm,
                                       lambda: self.casting.known_names(),
                                       get_directive=lambda: self.directive)
            self.annotator.on_new_characters = self._on_new_characters
            self.annotator.on_lines = self._on_lines
            self.annotator.on_progress = lambda b, c, d, t: self.broadcast(
                {"type": "progress", "ch": c, "done": d, "total": t})
            self.annotator.on_done = lambda b, c, f: self.broadcast(
                {"type": "ann_done", "ch": c, "failed": f})

        self._lock = threading.RLock()
        self.current_ch = -1
        self.chapter = None
        self.annotations: dict[int, Annotation] = {}
        self._subs: set[queue.Queue] = set()
        self._last_pos_save = 0.0
        self._queue_whole_book()

    # ---- events ---------------------------------------------------------------
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=500)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    def broadcast(self, event: dict):
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass

    # ---- annotation plumbing (mirrors the desktop app) -----------------------
    def _speakers_now(self):
        if not self.speakers:
            try:
                self.speakers = self.tts.speakers()
            except Exception as e:  # noqa: BLE001
                log.warning("speakers fetch: %s", e)
        return self.speakers

    def _on_new_characters(self, names, context):
        try:
            self.casting.auto_cast(names, context, self._speakers_now(), self.llm)
            self.broadcast({"type": "casting", "casting": self.casting_json()})
        except Exception:  # noqa: BLE001
            log.exception("auto_cast")

    def _spec(self, seg, ann: Annotation) -> RenderSpec:
        vid, mult = self.casting.resolve(ann.speaker)
        strength = min(STRENGTH_MAX,
                       (ann.strength if ann.strength is not None else 1.0) * mult)
        return RenderSpec(seg.text, vid, EMOTION_IDS[canon_emotion(ann.emotion)],
                          ann.energy, strength, self.cfg["audio_temperature"])

    def _apply_lines(self, ch_idx: int, lines: dict[int, Annotation]):
        with self._lock:
            if ch_idx != self.current_ch or self.chapter is None:
                return
            segs = self.chapter.segments
            for i, ann in lines.items():
                if i < len(segs):
                    self.annotations[i] = ann
                    self.scheduler.update_spec(i, self._spec(segs[i], ann))

    def _on_lines(self, book_id, ch_idx, lines):
        self._apply_lines(ch_idx, lines)
        self.broadcast({"type": "lines", "ch": ch_idx,
                        "lines": {i: a.to_json() for i, a in lines.items()}})

    def _queue_whole_book(self):
        if not self.annotator:
            return

        def worker():
            try:
                if self.casting.backfill_colors(self._speakers_now()):
                    self.broadcast({"type": "casting",
                                    "casting": self.casting_json()})
            except Exception:  # noqa: BLE001
                log.exception("color backfill")
            for ch in self.book["chapters"]:
                idx = ch["idx"]
                try:
                    path = library.annotation_path(self.cfg, self.book_id, idx)
                    doc = library.load_chapter(self.cfg, self.book_id, idx)
                    if Annotator.load_cached(path, doc.segments, self.llm.model,
                                             self.directive) is not None:
                        self.broadcast({"type": "ann_done", "ch": idx,
                                        "failed": False})
                        continue
                    self.annotator.submit(self.book_id, idx, doc.segments, path)
                except Exception:  # noqa: BLE001
                    log.exception("queue chapter %d", idx)
        threading.Thread(target=worker, daemon=True, name="web-book-scan").start()

    # ---- chapters --------------------------------------------------------------
    def ensure_chapter(self, idx: int):
        with self._lock:
            if idx == self.current_ch:
                return
            if not (0 <= idx < len(self.book["chapters"])):
                raise HTTPException(404, "no such chapter")
            self.chapter = library.load_chapter(self.cfg, self.book_id, idx)
            self.current_ch = idx
            self.annotations = {}
            self.scheduler.load_chapter(len(self.chapter.segments))
            if self.llm:
                self.annotator.priority_key = (self.book_id, idx)
                path = library.annotation_path(self.cfg, self.book_id, idx)
                cached = (Annotator.load_cached(path, self.chapter.segments,
                                                self.llm.model, self.directive)
                          or Annotator.load_partial(path, self.chapter.segments,
                                                    self.llm.model,
                                                    self.directive))
                if cached:
                    self._apply_lines(idx, cached)
                self.annotator.submit(self.book_id, idx, self.chapter.segments,
                                      path, front=True)
            else:
                self._apply_lines(idx, {s.i: Annotation()
                                        for s in self.chapter.segments})

    def chapter_json(self, idx: int) -> dict:
        self.ensure_chapter(idx)
        with self._lock:
            doc = self.chapter
            return {
                "idx": idx, "title": doc.title,
                "paragraphs": doc.paragraphs,
                "segments": [s.to_json() for s in doc.segments],
                "annotations": {i: a.to_json()
                                for i, a in self.annotations.items()},
            }

    def chapter_view_json(self, idx: int) -> dict:
        """Read-only chapter fetch for browsing: does NOT switch the session,
        so playback prefetch in another chapter keeps running untouched."""
        with self._lock:
            if idx == self.current_ch and self.chapter is not None:
                doc = self.chapter
                return {
                    "idx": idx, "title": doc.title,
                    "paragraphs": doc.paragraphs,
                    "segments": [s.to_json() for s in doc.segments],
                    "annotations": {i: a.to_json()
                                    for i, a in self.annotations.items()},
                }
        if not (0 <= idx < len(self.book["chapters"])):
            raise HTTPException(404, "no such chapter")
        doc = library.load_chapter(self.cfg, self.book_id, idx)
        anns = {}
        if self.llm:
            path = library.annotation_path(self.cfg, self.book_id, idx)
            anns = Annotator.load_partial(path, doc.segments, self.llm.model,
                                          self.directive)
        return {"idx": idx, "title": doc.title, "paragraphs": doc.paragraphs,
                "segments": [s.to_json() for s in doc.segments],
                "annotations": {i: a.to_json() for i, a in anns.items()}}

    # ---- playback support ------------------------------------------------------
    def set_cursor(self, ch: int, seg: int, volume: float | None):
        self.ensure_chapter(ch)
        self.scheduler.set_cursor(seg)
        # Save every position change immediately: "continue reading" must be
        # correct on any device the moment this one moves.
        if (ch, seg) != getattr(self, "_last_pos", None) \
                or time.monotonic() - self._last_pos_save > 5:
            self._last_pos = (ch, seg)
            self._last_pos_save = time.monotonic()
            pos = library.load_position(self.cfg, self.book_id)
            library.save_position(self.cfg, self.book_id, ch, seg,
                                  volume if volume is not None
                                  else pos.get("volume", 1.0))

    def audio_path(self, ch: int, i: int, timeout: float = 150) -> Path:
        self.ensure_chapter(ch)
        with self._lock:
            n = len(self.chapter.segments)
        if not (0 <= i < n):
            raise HTTPException(404, "no such segment")
        # Make sure the requested segment sits inside the prefetch window —
        # a seek or an out-of-window fetch must not wait forever.
        self.scheduler.set_cursor(i)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.scheduler.is_failed(i):
                raise HTTPException(422, "segment failed: %s"
                                    % self.scheduler.is_failed(i))
            p = self.scheduler.ready_path(i)
            if p:
                return p
            self.scheduler.wait_ready(i, 2.0)
        raise HTTPException(504, "render timed out")

    # ---- edits ------------------------------------------------------------------
    def edit_annotation(self, ch: int, i: int, speaker=None, emotion=None):
        """Works on the playing chapter (live) or a browsed one (disk only) —
        never switches which chapter the session renders."""
        with self._lock:
            live = ch == self.current_ch and self.chapter is not None
            ann = self.annotations.get(i) if live else None
        if not live:
            ann = self._disk_annotation(ch, i)
        if ann is None:
            raise HTTPException(409, "line not annotated yet")
        if speaker:
            ann.speaker = speaker
        if emotion:
            ann.emotion = canon_emotion(emotion)
        ann.fallback = False
        if live:
            self._apply_lines(ch, {i: ann})
        path = library.annotation_path(self.cfg, self.book_id, ch)
        try:
            data = json.loads(path.read_text())
            for e in data.get("lines", []):
                if e.get("i") == i:
                    e.update(ann.to_json())
                    break
            path.write_text(json.dumps(data))
        except (OSError, ValueError):
            pass
        self.broadcast({"type": "lines", "ch": ch, "lines": {i: ann.to_json()}})

    def _disk_annotation(self, ch: int, i: int) -> Annotation | None:
        if not self.llm or not (0 <= ch < len(self.book["chapters"])):
            return None
        try:
            doc = library.load_chapter(self.cfg, self.book_id, ch)
        except (OSError, ValueError):
            return None
        anns = Annotator.load_partial(
            library.annotation_path(self.cfg, self.book_id, ch),
            doc.segments, self.llm.model, self.directive)
        return anns.get(i)

    def rerender(self, ch: int, i: int):
        with self._lock:
            if ch == self.current_ch and self.chapter is not None:
                self.scheduler.invalidate(i)
                return
        # A browsed (non-playing) chapter: delete the cached wav directly.
        ann = self._disk_annotation(ch, i)
        if ann is None:
            return
        doc = library.load_chapter(self.cfg, self.book_id, ch)
        if not (0 <= i < len(doc.segments)):
            return
        spec = self._spec(doc.segments[i], ann)
        path = library.cache_dir(self.cfg, self.book_id) / (spec_key(spec) + ".wav")
        path.unlink(missing_ok=True)

    def mark_played(self, ch: int, seg: int) -> dict | None:
        """A segment finished playing naturally on some device."""
        moved = library.advance_furthest(self.cfg, self.book_id, self.book,
                                         ch, seg)
        if moved:
            self.broadcast({"type": "furthest", "furthest": moved})
        return (moved
                or library.load_progress(self.cfg, self.book_id).get("furthest"))

    def set_furthest(self, ch: int, seg: int) -> dict:
        """Manual override: mark everything up to (ch, seg) as read."""
        n = {m["idx"]: m["n_segments"] for m in self.book["chapters"]}
        if ch not in n or not (0 <= seg < max(1, n[ch])):
            raise HTTPException(400, "position outside the book")
        library.save_progress(self.cfg, self.book_id, ch, seg)
        f = {"chapter": ch, "segment": seg}
        self.broadcast({"type": "furthest", "furthest": f})
        return f

    def set_delivery(self, text: str):
        text = (text or "").strip()
        if text == self.directive:
            return
        self.directive = text
        library.save_directive(self.cfg, self.book_id, text)
        if self.llm:
            with self._lock:
                cur = self.current_ch
                self.current_ch = -1  # force ensure_chapter to re-annotate
            if cur >= 0:
                self.ensure_chapter(cur)
            self._queue_whole_book()
        self.broadcast({"type": "delivery", "text": text})

    def reannotate(self):
        """Throw away every annotation for the book and run the LLM again."""
        if not self.llm:
            raise HTTPException(400, "no LLM configured")
        library.invalidate_annotations(self.cfg, self.book_id)
        self.annotator.epoch += 1  # a running job restarts from the blank cache
        with self._lock:
            cur = self.current_ch
            self.current_ch = -1  # force ensure_chapter to resubmit
        if cur >= 0:
            self.ensure_chapter(cur)
        self._queue_whole_book()
        self.broadcast({"type": "reannotate"})

    def recast_all(self):
        with self._lock:
            if self.chapter is not None:
                self._apply_lines(self.current_ch, dict(self.annotations))

    def casting_json(self) -> dict:
        counts: dict[str, int] = {}
        with self._lock:
            for a in self.annotations.values():
                counts[a.speaker] = counts.get(a.speaker, 0) + 1
        return {"narrator": self.casting.narrator,
                "characters": self.casting.characters,
                "line_counts": counts}

    def activity(self) -> dict | None:
        """What this session's renderer is doing right now, or None."""
        with self._lock:
            if self.chapter is None:
                return None
            busy = self.scheduler.inflight()
            if not busy:
                return None
            return {"state": "rendering", "detail": "%s · %s · line %d"
                    % (self.book["title"], self.chapter.title, busy[0] + 1)}

    def stop(self):
        self.scheduler.stop()
        if self.annotator:
            self.annotator.stop()


# ---- application ----------------------------------------------------------------
app = FastAPI(title="BookVoice")
_cfg = config.load()
_sessions: dict[str, BookSession] = {}
_sessions_lock = threading.Lock()
MAX_SESSIONS = 2

# Anything that means "somebody is actively using the audiobook" bumps this;
# the idle pre-renderer stays away while it is fresh.
_last_activity = time.time()


def _touch():
    global _last_activity
    _last_activity = time.time()


_idle = IdlePrerenderer(_cfg, lambda: _last_activity,
                        has_session=lambda: bool(_sessions))


def get_session(book_id: str) -> BookSession:
    with _sessions_lock:
        ses = _sessions.get(book_id)
        if ses is None:
            while len(_sessions) >= MAX_SESSIONS:
                old_id, old = next(iter(_sessions.items()))
                del _sessions[old_id]
                old.stop()
            ses = BookSession(_cfg, book_id)
            _sessions[book_id] = ses
        return ses


def drop_sessions():
    with _sessions_lock:
        for ses in _sessions.values():
            ses.stop()
        _sessions.clear()


# ---- static -----------------------------------------------------------------------
@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/sw.js")
def service_worker():
    # Served from the root so its scope covers the whole app.
    return FileResponse(STATIC / "sw.js", media_type="text/javascript")


@app.get("/manifest.json")
def manifest():
    return FileResponse(STATIC / "manifest.json",
                        media_type="application/manifest+json")


@app.get("/static/{name}")
def static_file(name: str):
    p = (STATIC / name).resolve()
    if not p.is_file() or p.parent != STATIC.resolve():
        raise HTTPException(404)
    return FileResponse(p)


# ---- library ----------------------------------------------------------------------
@app.get("/api/books")
def books():
    out = library.list_books(_cfg)
    for b in out:
        b["m4b"] = export.load_manifest(_cfg, b["id"]) is not None
        try:
            b["stats"] = export.book_stats(_cfg, b)
        except Exception:  # noqa: BLE001
            log.exception("stats %s", b["id"])
    return out


@app.get("/api/book/{bid}/stats")
def book_stats(bid: str):
    ses = get_session(bid)
    return export.book_stats(_cfg, ses.book)


@app.get("/api/continue")
def continue_reading():
    """The furthest naturally-read position of the most recently used book.

    "Furthest" moves only when lines finish playing in unbroken order, so
    chapter browsing or an accidental click-ahead never shunts it."""
    best = None
    for b in library.list_books(_cfg):
        mtime = 0.0
        for name in ("position.json", "progress.json"):
            try:
                mtime = max(mtime, (library.book_dir(_cfg, b["id"]) / name)
                            .stat().st_mtime)
            except OSError:
                pass
        if not mtime or (best and mtime <= best["_mtime"]):
            continue
        resume = library.next_after_furthest(_cfg, b["id"], b)
        if resume is None:  # never played naturally: fall back to the cursor
            pos = library.load_position(_cfg, b["id"])
            resume = {"chapter": pos.get("chapter", 0),
                      "segment": pos.get("segment", 0)}
        ch = min(resume["chapter"], len(b["chapters"]) - 1)
        best = {"_mtime": mtime, "book_id": b["id"], "title": b["title"],
                "chapter": ch, "segment": resume["segment"],
                "chapter_title": b["chapters"][ch]["title"],
                "n_segments": b["chapters"][ch]["n_segments"]}
    if best:
        best.pop("_mtime")
    return best or {}


@app.get("/api/version")
def version():
    """Newest static-file mtime: the client reloads itself when it changes."""
    try:
        mt = max(int(p.stat().st_mtime) for p in STATIC.iterdir()
                 if p.is_file())
    except (OSError, ValueError):
        mt = 0
    return {"version": mt}


@app.post("/api/import/url")
def import_url(body: dict):
    url = (body.get("url") or "").strip()
    if not url:
        raise HTTPException(400, "no url")
    try:
        bid = library.import_book(_cfg, url)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(422, str(e)) from e
    return {"book_id": bid}


@app.post("/api/import/file")
def import_file(file: UploadFile):
    updir = config.DATA_DIR / "uploads"
    updir.mkdir(parents=True, exist_ok=True)
    dest = updir / Path(file.filename or "book").name
    dest.write_bytes(file.file.read())
    try:
        bid = library.import_book(_cfg, str(dest))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(422, str(e)) from e
    return {"book_id": bid}


# ---- book --------------------------------------------------------------------------
@app.get("/api/book/{bid}")
def book_info(bid: str):
    _touch()
    ses = get_session(bid)
    furthest = library.load_progress(_cfg, bid).get("furthest")
    return {"book": ses.book,
            "position": library.load_position(_cfg, bid),
            "furthest": furthest,
            "resume": library.next_after_furthest(_cfg, bid, ses.book),
            "llm_enabled": ses.llm is not None}


@app.get("/api/book/{bid}/chapter/{ch}")
def chapter(bid: str, ch: int, view: int = 0):
    """view=1: read-only browse — leaves playback prefetch on its chapter."""
    ses = get_session(bid)
    return ses.chapter_view_json(ch) if view else ses.chapter_json(ch)


@app.get("/api/book/{bid}/audio/{ch}/{i}")
def audio(bid: str, ch: int, i: int):
    _touch()
    p = get_session(bid).audio_path(ch, i)
    return FileResponse(p, media_type="audio/wav",
                        headers={"Cache-Control": "no-store"})


_mic = MicBroadcaster(_cfg.get("mic_sink", "ponybook_sink"))


@app.post("/api/book/{bid}/mic/{ch}/{i}")
def mic_play(bid: str, ch: int, i: int, body: dict = None):  # noqa: RUF013
    """Render segment i and play it into the virtual mic. Blocks until the
    segment finishes (done=true) or is interrupted (done=false)."""
    _touch()
    p = get_session(bid).audio_path(ch, i)
    vol = 1.0
    if body and body.get("volume") is not None:
        try:
            vol = float(body["volume"])
        except (TypeError, ValueError):
            pass
    return {"done": _mic.play(p, vol)}


@app.post("/api/mic/stop")
def mic_stop():
    _mic.stop()
    return {"ok": True}


@app.post("/api/book/{bid}/cursor")
def cursor(bid: str, body: dict):
    _touch()
    get_session(bid).set_cursor(int(body["ch"]), int(body["seg"]),
                                body.get("volume"))
    return {"ok": True}


@app.post("/api/book/{bid}/played")
def played(bid: str, body: dict):
    """A segment finished playing naturally (not a seek)."""
    _touch()
    f = get_session(bid).mark_played(int(body["ch"]), int(body["seg"]))
    return {"furthest": f}


@app.post("/api/book/{bid}/progress")
def set_progress(bid: str, body: dict):
    """Manually mark everything up to (ch, seg) as read."""
    _touch()
    f = get_session(bid).set_furthest(int(body["ch"]), int(body["seg"]))
    return {"furthest": f}


# ---- m4b export -----------------------------------------------------------------
_export_jobs: dict[str, dict] = {}
_export_lock = threading.Lock()


@app.get("/api/book/{bid}/export")
def export_status(bid: str):
    with _export_lock:
        job = _export_jobs.get(bid)
        if job:
            return dict(job)
    ses = get_session(bid)
    return export.status(_cfg, ses.book)


@app.post("/api/book/{bid}/export")
def export_start(bid: str):
    ses = get_session(bid)
    with _export_lock:
        if _export_jobs.get(bid, {}).get("state") == "building":
            return dict(_export_jobs[bid])
        _export_jobs[bid] = {"state": "building", "detail": "starting"}

    def worker():
        def prog(msg):
            with _export_lock:
                _export_jobs[bid] = {"state": "building", "detail": msg}
        try:
            export.build(_cfg, ses.book, prog)
            with _export_lock:
                _export_jobs.pop(bid, None)
            ses.broadcast({"type": "export", "state": "ready"})
        except export.ExportError as e:
            with _export_lock:
                _export_jobs[bid] = {"state": "error", "detail": str(e)}
        except Exception as e:  # noqa: BLE001
            log.exception("export %s", bid)
            with _export_lock:
                _export_jobs[bid] = {"state": "error", "detail": str(e)}
    threading.Thread(target=worker, daemon=True,
                     name="export-" + bid).start()
    return {"state": "building", "detail": "starting"}


@app.get("/api/book/{bid}/export/download")
def export_download(bid: str):
    ses = get_session(bid)
    m = export.load_manifest(_cfg, bid)
    if m is None:
        raise HTTPException(404, "no export built yet")
    return FileResponse(export.export_dir(_cfg, bid) / m["file"],
                        media_type="audio/mp4", filename=m["file"])


@app.get("/api/activity")
def activity():
    """What the pipeline is doing right now: live session renders first,
    then the idle pre-renderer's state."""
    with _sessions_lock:
        sessions = list(_sessions.values())
    for ses in sessions:
        act = ses.activity()
        if act:
            return act
    st = dict(_idle.status)
    if not _cfg.get("idle_prerender", True):
        return {"state": "off", "detail": "idle pre-render disabled"}
    return st


@app.get("/api/idle")
def idle_status():
    return {"enabled": bool(_cfg.get("idle_prerender", True)), **_idle.status}


@app.post("/api/idle")
def idle_toggle(body: dict):
    """Turn the idle pre-renderer on or off (persisted)."""
    _cfg["idle_prerender"] = bool(body.get("enabled", True))
    config.save(_cfg)
    return {"enabled": _cfg["idle_prerender"]}


@app.post("/api/book/{bid}/annotation/{ch}/{i}")
def edit_annotation(bid: str, ch: int, i: int, body: dict):
    get_session(bid).edit_annotation(ch, i, body.get("speaker"),
                                     body.get("emotion"))
    return {"ok": True}


@app.post("/api/book/{bid}/rerender/{ch}/{i}")
def rerender(bid: str, ch: int, i: int):
    get_session(bid).rerender(ch, i)
    return {"ok": True}


@app.get("/api/book/{bid}/events")
def events(bid: str):
    ses = get_session(bid)
    q = ses.subscribe()

    def gen():
        try:
            yield ": connected\n\n"
            while True:
                try:
                    item = q.get(timeout=15)
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                yield "data: %s\n\n" % json.dumps(item)
        finally:
            ses.unsubscribe(q)
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store"})


# ---- casting ------------------------------------------------------------------------
@app.get("/api/book/{bid}/delivery")
def get_delivery(bid: str):
    return {"text": get_session(bid).directive}


@app.post("/api/book/{bid}/delivery")
def set_delivery(bid: str, body: dict):
    get_session(bid).set_delivery(body.get("text", ""))
    return {"ok": True}


@app.post("/api/book/{bid}/reannotate")
def reannotate(bid: str):
    get_session(bid).reannotate()
    return {"ok": True}


@app.get("/api/book/{bid}/casting")
def casting(bid: str):
    return get_session(bid).casting_json()


@app.post("/api/book/{bid}/casting")
def set_casting(bid: str, body: dict):
    ses = get_session(bid)
    name = body.get("name")
    if name == NARRATOR:
        if "voice_id" in body:
            ses.casting.set_narrator_voice(int(body["voice_id"]))
        if "strength_mult" in body:
            ses.casting.set_strength(NARRATOR, float(body["strength_mult"]))
    elif name:
        if "voice_id" in body:
            ses.casting.set_voice(name, int(body["voice_id"]), source="user")
        if "strength_mult" in body:
            ses.casting.set_strength(name, float(body["strength_mult"]))
    if name and "color" in body:
        try:
            ses.casting.set_color(name, body["color"])
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
    ses.recast_all()
    ses.broadcast({"type": "casting", "casting": ses.casting_json()})
    return {"ok": True}


@app.get("/api/speakers")
def speakers():
    try:
        return TTSClient(_cfg["tts_url"]).speakers()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, "TTS server unreachable: %s" % e) from e


@app.get("/api/preview/{voice_id}")
def preview(voice_id: int, strength: float = 1.0):
    spec = RenderSpec(PREVIEW_TEXT, voice_id, 0, 0.4,
                      min(STRENGTH_MAX, strength), _cfg["audio_temperature"])
    out = config.DATA_DIR / "preview.wav"
    try:
        TTSClient(_cfg["tts_url"]).synth(spec, out)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e)) from e
    return Response(out.read_bytes(), media_type="audio/wav")


# ---- settings ------------------------------------------------------------------------
@app.get("/api/settings")
def get_settings():
    c = dict(_cfg)
    c["llm"] = dict(c["llm"])
    c["llm"]["api_key"] = "•••" if c["llm"]["api_key"] else ""
    return {k: c[k] for k in ("tts_url", "llm", "prefetch_segments",
                              "max_inflight", "audio_temperature",
                              "cache_cap_mb")}


@app.post("/api/settings")
def set_settings(body: dict):
    for k in ("tts_url", "prefetch_segments", "max_inflight",
              "audio_temperature", "cache_cap_mb"):
        if k in body:
            _cfg[k] = body[k]
    llm = body.get("llm") or {}
    for k in ("base_url", "model"):
        if k in llm:
            _cfg["llm"][k] = llm[k]
    if llm.get("api_key") and llm["api_key"] != "•••":
        _cfg["llm"]["api_key"] = llm["api_key"]
    config.save(_cfg)
    drop_sessions()  # sessions rebuild lazily with the new settings
    return {"ok": True}


@app.get("/api/health")
def health():
    try:
        h = TTSClient(_cfg["tts_url"]).health(timeout=3)
    except Exception as e:  # noqa: BLE001
        h = {"status": "unreachable", "error": str(e)}
    return {"tts": h, "llm_configured": bool(_cfg["llm"]["api_key"])
            or "openai.com" not in _cfg["llm"]["base_url"]}


def main():
    import argparse

    import uvicorn
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
