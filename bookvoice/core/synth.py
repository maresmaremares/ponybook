"""Prefetch scheduler: keeps a window of segments rendered ahead of playback.

The moss-tts server serializes all synthesis on a global lock, so more than
2-3 requests in flight gain nothing. The scheduler re-derives the wanted
window from the current cursor on every wake, so seeks re-prioritize
automatically. Rendered audio lands in a content-addressed wav cache, so
completion order does not matter and re-listens are instant.
"""

import hashlib
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .model import RenderSpec
from .tts_client import PermanentTTSError, TTSClient, TTSUnavailable

log = logging.getLogger("bookvoice.synth")


def spec_key(spec: RenderSpec) -> str:
    blob = json.dumps(spec.key_json(), sort_keys=True, ensure_ascii=True)
    return hashlib.sha1(blob.encode()).hexdigest()


class SynthScheduler:
    def __init__(self, client: TTSClient, cache_dir: Path,
                 max_inflight: int = 2, prefetch: int = 8):
        self.client = client
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.prefetch = prefetch
        self.max_inflight = max_inflight

        self._cv = threading.Condition()
        self._specs: list[RenderSpec | None] = []
        self._events: list[threading.Event] = []
        self._failed: dict[int, str] = {}
        self._durations: dict[int, float] = {}
        self._inflight: set[int] = set()
        self._cursor = 0
        self._gen = 0
        self._quit = False
        self._error_until = 0.0

        # UI callbacks (set by the app; must be thread-safe, e.g. idle_add).
        self.on_segment_ready = None   # fn(i)
        self.on_error = None           # fn(message)

        self._pool = ThreadPoolExecutor(max_workers=max_inflight,
                                        thread_name_prefix="synth")
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="synth-scheduler")
        self._thread.start()

    # ---- state supplied by the app ----------------------------------------
    def load_chapter(self, n_segments: int):
        with self._cv:
            self._gen += 1
            self._specs = [None] * n_segments
            self._events = [threading.Event() for _ in range(n_segments)]
            self._failed = {}
            self._durations = {}
            self._inflight = set()
            self._cursor = 0
            self._cv.notify_all()

    def update_spec(self, i: int, spec: RenderSpec):
        with self._cv:
            if i >= len(self._specs):
                return
            self._specs[i] = spec
            self._failed.pop(i, None)
            if self.path_for(spec).exists():
                self._events[i].set()
            else:
                self._events[i].clear()
            self._cv.notify_all()

    def set_cursor(self, i: int):
        with self._cv:
            self._cursor = i
            self._cv.notify_all()

    def invalidate(self, i: int):
        """Force a re-render of segment i (deletes the cached wav)."""
        with self._cv:
            spec = self._specs[i] if i < len(self._specs) else None
            if spec:
                try:
                    self.path_for(spec).unlink(missing_ok=True)
                except OSError:
                    pass
                self._events[i].clear()
            self._failed.pop(i, None)
            self._cv.notify_all()

    # ---- queries -----------------------------------------------------------
    def path_for(self, spec: RenderSpec) -> Path:
        return self.cache_dir / (spec_key(spec) + ".wav")

    def ready_path(self, i: int) -> Path | None:
        with self._cv:
            spec = self._specs[i] if i < len(self._specs) else None
        if spec:
            p = self.path_for(spec)
            if p.exists():
                return p
        return None

    def wait_ready(self, i: int, timeout: float) -> bool:
        with self._cv:
            if i >= len(self._events):
                return False
            ev = self._events[i]
        return ev.wait(timeout)

    def is_failed(self, i: int) -> str | None:
        with self._cv:
            return self._failed.get(i)

    def inflight(self) -> list[int]:
        """Segment indices currently being rendered."""
        with self._cv:
            return sorted(self._inflight)

    def duration(self, i: int) -> float | None:
        with self._cv:
            return self._durations.get(i)

    def stop(self):
        with self._cv:
            self._quit = True
            self._gen += 1
            self._cv.notify_all()
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ---- internals ----------------------------------------------------------
    def _loop(self):
        while True:
            with self._cv:
                if self._quit:
                    return
                now = time.monotonic()
                submitted = self._submit_locked() if now >= self._error_until else 0
                if not submitted:
                    self._cv.wait(timeout=2.0)

    def _candidates(self):
        """Render order: the priority window at the cursor first, then the
        REST OF THE CHAPTER (cursor forward, then wrap to the start). The
        scheduler never idles while any annotated line is unrendered."""
        total = len(self._specs)
        window_end = min(total, self._cursor + self.prefetch)
        yield from range(self._cursor, window_end)
        yield from range(window_end, total)
        yield from range(0, min(self._cursor, total))

    def _submit_locked(self) -> int:
        n = 0
        for i in self._candidates():
            if len(self._inflight) >= self.max_inflight:
                break
            spec = self._specs[i]
            if (spec is None or i in self._inflight or i in self._failed
                    or self._events[i].is_set()):
                continue
            if self.path_for(spec).exists():
                self._events[i].set()
                continue
            self._inflight.add(i)
            try:
                self._pool.submit(self._render, self._gen, i, spec)
            except RuntimeError:  # pool shut down (app exit) — stop scheduling
                self._inflight.discard(i)
                self._quit = True
                return n
            n += 1
        return n

    def _render(self, gen: int, i: int, spec: RenderSpec):
        key = spec_key(spec)
        path = self.path_for(spec)
        err = None
        dur = None
        try:
            dur = self.client.synth(spec, path,
                                    cancelled=lambda: self._gen != gen or self._quit)
        except PermanentTTSError as e:
            err = ("failed", str(e))
        except TTSUnavailable as e:
            err = ("unavailable", str(e))
        except Exception as e:  # noqa: BLE001 - a worker must never die silently
            log.exception("render %d", i)
            err = ("unavailable", str(e))
        with self._cv:
            if self._gen != gen:
                return
            self._inflight.discard(i)
            cur = self._specs[i] if i < len(self._specs) else None
            if err is None:
                if cur and spec_key(cur) == key:
                    self._durations[i] = dur
                    self._events[i].set()
                    if self.on_segment_ready:
                        self.on_segment_ready(i)
            elif err[0] == "failed":
                self._failed[i] = err[1]
                self._events[i].set()  # the player checks is_failed and skips
                if self.on_error:
                    self.on_error("line %d failed: %s" % (i + 1, err[1]))
            else:
                # Server unavailable: back off, then the loop resubmits.
                self._error_until = time.monotonic() + 5.0
                if self.on_error:
                    self.on_error("TTS server unreachable — retrying…")
            self._cv.notify_all()
