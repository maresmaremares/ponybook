"""Playback thread: a GStreamer playbin state machine fed by the wav cache."""

import logging
import queue
import threading
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

log = logging.getLogger("bookvoice.player")

Gst.init(None)

GAP_SEGMENT = 0.10   # seconds of silence between segments in one paragraph
GAP_PARAGRAPH = 0.35  # seconds of silence between paragraphs


class Player:
    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.cmd: queue.Queue = queue.Queue()

        # Callbacks (the app wraps them in GLib.idle_add).
        self.on_cursor = None       # fn(i) - a segment starts
        self.on_state = None        # fn("playing"|"paused")
        self.on_buffering = None    # fn(bool)
        self.on_chapter_end = None  # fn()
        self.on_played = None       # fn(i) - segment i finished naturally

        self._playbin = Gst.ElementFactory.make("playbin", "bookvoice")
        self._volume = 1.0
        self._extra_gap = 0.0
        self._segments = []
        self._cursor = 0
        self._want_play = False
        self._in_segment = False
        self._buffering_shown = False
        self._quit = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name="player")
        self._thread.start()

    # ---- API (thread-safe: everything goes through the queue) -------------
    def load_chapter(self, segments, start_at: int = 0):
        self.cmd.put(("chapter", segments, start_at))

    def play(self):
        self.cmd.put(("play",))

    def pause(self):
        self.cmd.put(("pause",))

    def toggle(self):
        self.cmd.put(("toggle",))

    def seek(self, i: int):
        self.cmd.put(("seek", i))

    def step(self, delta: int):
        self.cmd.put(("step", delta))

    def set_volume(self, v: float):
        self.cmd.put(("volume", v))

    def set_gap(self, seconds: float):
        """Extra pause between lines, on top of the base gaps."""
        self.cmd.put(("gap", max(0.0, seconds)))

    def stop(self):
        self._quit = True
        self.cmd.put(("quit",))

    @property
    def cursor(self) -> int:
        return self._cursor

    # ---- internals ---------------------------------------------------------
    def _emit(self, cb, *args):
        if cb:
            try:
                cb(*args)
            except Exception:  # noqa: BLE001
                log.exception("player callback")

    def _stop_pipeline(self):
        self._playbin.set_state(Gst.State.NULL)
        self._in_segment = False

    def _loop(self):
        gap_until = 0.0
        while not self._quit:
            try:
                cmd = self.cmd.get(timeout=0.1)
            except queue.Empty:
                cmd = None

            if cmd:
                op = cmd[0]
                if op == "quit":
                    break
                elif op == "chapter":
                    self._stop_pipeline()
                    self._segments = cmd[1]
                    self._cursor = min(cmd[2], max(0, len(self._segments) - 1))
                    self.scheduler.set_cursor(self._cursor)
                    self._emit(self.on_cursor, self._cursor)
                elif op == "play":
                    self._want_play = True
                    if self._in_segment:
                        self._playbin.set_state(Gst.State.PLAYING)
                    self._emit(self.on_state, "playing")
                elif op == "pause":
                    self._want_play = False
                    if self._in_segment:
                        self._playbin.set_state(Gst.State.PAUSED)
                    self._emit(self.on_state, "paused")
                elif op == "toggle":
                    self.cmd.put(("pause" if self._want_play else "play",))
                elif op == "seek":
                    self._stop_pipeline()
                    self._cursor = max(0, min(cmd[1], len(self._segments) - 1))
                    self.scheduler.set_cursor(self._cursor)
                    self._emit(self.on_cursor, self._cursor)
                    gap_until = 0.0
                elif op == "step":
                    self.cmd.put(("seek", self._cursor + cmd[1]))
                elif op == "volume":
                    self._volume = cmd[1]
                    self._playbin.set_property("volume", self._volume)
                elif op == "gap":
                    self._extra_gap = cmd[1]
                continue  # re-read the queue before doing work

            if self._in_segment:
                msg = self._playbin.get_bus().timed_pop_filtered(
                    50 * Gst.MSECOND,
                    Gst.MessageType.EOS | Gst.MessageType.ERROR)
                if msg is None:
                    continue
                if msg.type == Gst.MessageType.ERROR:
                    err, dbg = msg.parse_error()
                    log.error("gst: %s (%s)", err, dbg)
                self._stop_pipeline()
                prev = self._segments[self._cursor] if self._cursor < len(self._segments) else None
                self._emit(self.on_played, self._cursor)
                self._cursor += 1
                self.scheduler.set_cursor(self._cursor)
                if self._cursor >= len(self._segments):
                    self._want_play = False
                    self._emit(self.on_state, "paused")
                    self._emit(self.on_chapter_end)
                    continue
                cur = self._segments[self._cursor]
                para_break = prev and cur.para != prev.para
                gap = ((GAP_PARAGRAPH if para_break else GAP_SEGMENT)
                       + self._extra_gap * (1.5 if para_break else 1.0))
                gap_until = time.monotonic() + gap
                continue

            if not self._want_play or not self._segments:
                continue
            if self._cursor >= len(self._segments):
                continue
            if time.monotonic() < gap_until:
                continue

            # Start the next segment.
            fail = self.scheduler.is_failed(self._cursor)
            if fail:
                log.warning("skipping failed segment %d: %s", self._cursor, fail)
                self._cursor += 1
                self.scheduler.set_cursor(self._cursor)
                self._emit(self.on_cursor, self._cursor)
                continue
            path = self.scheduler.ready_path(self._cursor)
            if path is None:
                if not self.scheduler.wait_ready(self._cursor, 0.3):
                    if not self._buffering_shown:
                        self._buffering_shown = True
                        self._emit(self.on_buffering, True)
                    continue
                path = self.scheduler.ready_path(self._cursor)
                if path is None:
                    continue  # failed segment; the next pass skips it
            if self._buffering_shown:
                self._buffering_shown = False
                self._emit(self.on_buffering, False)
            self._playbin.set_property("uri", path.as_uri())
            self._playbin.set_property("volume", self._volume)
            self._playbin.set_state(Gst.State.PLAYING)
            self._in_segment = True
            self._emit(self.on_cursor, self._cursor)

        self._stop_pipeline()
