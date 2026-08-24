"""Idle pre-renderer: fill the wav cache for every book while the box rests.

Runs inside the web server. It fills ALL THE TIME — the only things that
make it step aside are:
- audio actively being served for playback right now (it yields between
  segments so live lines never queue behind background fill),
- a blocked process (a game needing the GPU, TF2 by default),
- an unhealthy TTS server.

Books are processed most-recently-read first; inside a book, rendering
starts at the reading position and wraps to the beginning. Only chapters
with complete cached annotations are rendered (annotation itself costs LLM
tokens and stays a foreground decision). Renders go one at a time and the
gates are re-checked between segments, so the moment the user (or their
game) comes back the worker steps aside within one segment.
"""

import logging
import subprocess
import threading
import time

from .. import library
from ..core import export
from ..core.annotate import Annotator
from ..core.casting import CastingStore
from ..core.model import (EMOTION_IDS, STRENGTH_MAX, RenderSpec,
                          canon_emotion)
from ..core.synth import spec_key
from ..core.tts_client import PermanentTTSError, TTSClient, TTSUnavailable

log = logging.getLogger("bookvoice.idle")

# Processes that block idle rendering (config "idle_block_process_regex").
DEFAULT_BLOCK_PATTERN = "tf_linux64|tf_win64|hl2_linux"
PLAYBACK_QUIET_SEC = 15  # audio served this recently = playback in progress
CHECK_EVERY = 10         # seconds between gate polls while blocked
GATE_CACHE_SEC = 20      # how long a system-gate verdict is trusted mid-run


class IdlePrerenderer:
    def __init__(self, cfg: dict, get_last_activity, has_session=lambda: False):
        self.cfg = cfg
        self.get_last_activity = get_last_activity
        self.has_session = has_session
        self.status = {"state": "starting", "detail": ""}
        self._skip: set[str] = set()   # spec keys that failed permanently
        self._gate_ok = False
        self._gate_at = 0.0
        threading.Thread(target=self._loop, daemon=True,
                         name="idle-prerender").start()

    # ---- gates ---------------------------------------------------------------
    def _blocked_process_running(self) -> bool:
        pattern = self.cfg.get("idle_block_process_regex",
                               DEFAULT_BLOCK_PATTERN)
        if not pattern:
            return False
        try:
            r = subprocess.run(["pgrep", "-f", pattern],
                               capture_output=True, timeout=5)
            return r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _gates(self, cheap_only: bool = False) -> str | None:
        """Returns None when idle work may proceed, else the blocking reason.

        The fill runs ALWAYS — it only pauses while audio is being served
        for live playback (each played line touches the activity clock, so
        continuous listening keeps the worker out of the GPU's way; a pause
        longer than PLAYBACK_QUIET_SEC resumes the fill immediately)."""
        if not self.cfg.get("idle_prerender", True):
            return "disabled in config"
        if time.time() - self.get_last_activity() < PLAYBACK_QUIET_SEC:
            return "playback in progress"
        if cheap_only and time.monotonic() - self._gate_at < GATE_CACHE_SEC:
            return None if self._gate_ok else "blocked (cached verdict)"
        self._gate_at = time.monotonic()
        self._gate_ok = False
        if self._blocked_process_running():
            return "a blocked process (game) is running"
        try:
            h = TTSClient(self.cfg["tts_url"]).health(timeout=3)
            if not h.get("model_loaded"):
                return "TTS model not loaded"
        except Exception:  # noqa: BLE001
            return "TTS server unreachable"
        self._gate_ok = True
        return None

    # ---- work ----------------------------------------------------------------
    def _books_by_recency(self):
        def stamp(b):
            m = 0.0
            for name in ("position.json", "progress.json"):
                try:
                    m = max(m, (library.book_dir(self.cfg, b["id"]) / name)
                            .stat().st_mtime)
                except OSError:
                    pass
            return -m
        return sorted(library.list_books(self.cfg), key=stamp)

    def _chapter_order(self, book) -> list[int]:
        """Reading order from the current position, wrapping to the start."""
        idxs = [m["idx"] for m in book["chapters"]]
        f = library.load_progress(self.cfg, book["id"]).get("furthest")
        start = (f["chapter"] if f
                 else library.load_position(self.cfg, book["id"]).get("chapter", 0))
        at = idxs.index(start) if start in idxs else 0
        return idxs[at:] + idxs[:at]

    def _render_book(self, book, tts: TTSClient) -> bool:
        """Render everything missing for one book. False = gate closed."""
        bid = book["id"]
        casting = CastingStore(library.casting_path(self.cfg, bid),
                               self.cfg["narrator_voice_id"],
                               self.cfg["default_voice_id"])
        directive = library.load_directive(self.cfg, bid)
        model = self.cfg["llm"]["model"]
        cache = library.cache_dir(self.cfg, bid)
        for ch_idx in self._chapter_order(book):
            try:
                doc = library.load_chapter(self.cfg, bid, ch_idx)
            except (OSError, ValueError):
                continue
            anns = Annotator.load_cached(
                library.annotation_path(self.cfg, bid, ch_idx),
                doc.segments, model, directive)
            if anns is None:
                continue  # not annotated yet; annotation stays foreground
            for seg in doc.segments:
                ann = anns.get(seg.i)
                if ann is None:
                    continue
                vid, mult = casting.resolve(ann.speaker)
                strength = min(STRENGTH_MAX,
                               (ann.strength if ann.strength is not None
                                else 1.0) * mult)
                spec = RenderSpec(seg.text, vid,
                                  EMOTION_IDS[canon_emotion(ann.emotion)],
                                  ann.energy, strength,
                                  self.cfg["audio_temperature"])
                key = spec_key(spec)
                path = cache / (key + ".wav")
                if path.exists() or key in self._skip:
                    continue
                if self._gates(cheap_only=True):
                    return False
                self.status = {"state": "rendering", "detail":
                               "%s · %s · line %d" % (book["title"],
                                                      doc.title, seg.i + 1)}
                try:
                    tts.synth(spec, path)
                except PermanentTTSError as e:
                    log.warning("idle render permanent failure: %s", e)
                    self._skip.add(key)
                except TTSUnavailable:
                    return False
                except Exception:  # noqa: BLE001
                    log.exception("idle render")
                    return False
        return True

    def _loop(self):
        time.sleep(5)  # let the server settle first
        while True:
            reason = self._gates()
            if reason:
                self.status = {"state": "waiting", "detail": reason}
                time.sleep(CHECK_EVERY)
                continue
            done_everything = True
            for book in self._books_by_recency():
                if not self._render_book(book, TTSClient(self.cfg["tts_url"])):
                    done_everything = False
                    break
                # Book fully rendered: bake/refresh the shareable m4b.
                try:
                    self.status = {"state": "exporting",
                                   "detail": book["title"]}
                    export.ensure(self.cfg, book)
                except export.ExportError as e:
                    log.info("export skipped for %r: %s", book["title"], e)
                except Exception:  # noqa: BLE001
                    log.exception("export %s", book["id"])
            if done_everything:
                self.status = {"state": "complete",
                               "detail": "all annotated audio rendered"}
                library.prune_cache(self.cfg)
                time.sleep(CHECK_EVERY * 4)
            else:
                time.sleep(CHECK_EVERY)
