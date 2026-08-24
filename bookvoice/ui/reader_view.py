"""The follow-along text view: per-segment tags, highlight, click-to-seek."""

import bisect
import colorsys
import hashlib
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gtk, Pango  # noqa: E402

from ..core.model import EMOTION_IDS, NARRATOR  # noqa: E402


def speaker_color(name: str) -> str:
    """A deterministic, readable foreground color for a character."""
    h = int(hashlib.sha1(name.encode()).hexdigest()[:8], 16)
    hue = (h % 360) / 360.0
    r, g, b = colorsys.hls_to_rgb(hue, 0.38, 0.75)
    return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))


class ReaderView(Gtk.ScrolledWindow):
    def __init__(self):
        super().__init__()
        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.view = Gtk.TextView(editable=False, cursor_visible=False,
                                 wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                 left_margin=24, right_margin=24,
                                 top_margin=16, bottom_margin=200)
        self.view.set_pixels_below_lines(10)
        self.view.override_font(Pango.FontDescription("Serif 12.5"))
        self.buf = self.view.get_buffer()
        self.add(self.view)

        self._segments = []
        self._para_base: list[int] = []
        self._starts: list[int] = []
        self._annotations = {}
        self._current = -1
        self._user_scrolled_at = 0.0
        self._autoscroll_at = 0.0

        self._tag_current = self.buf.create_tag(
            "current", background="#f6c945", background_full_height=True,
            foreground="#1a1a1a")
        self._speaker_tags = {}

        self.view.connect("button-press-event", self._on_button)
        self.view.set_property("has-tooltip", True)
        self.view.connect("query-tooltip", self._on_tooltip)
        self.get_vadjustment().connect("value-changed", self._on_scroll)

        # Callbacks set by the window.
        self.on_seek = None            # fn(i)
        self.on_reassign = None        # fn(i, speaker_name)
        self.on_change_emotion = None  # fn(i, emotion_name)
        self.on_rerender = None        # fn(i)
        self.character_names = lambda: []   # fn() -> list[str]

    # ---- content -----------------------------------------------------------
    def load_chapter(self, paragraphs, segments):
        self.buf.set_text("")
        self._speaker_tags = {}
        table = self.buf.get_tag_table()
        old_tags = []
        table.foreach(old_tags.append)
        for t in old_tags:
            if t is not self._tag_current:
                table.remove(t)
        self._segments = segments
        self._annotations = {}
        self._current = -1

        text = "\n\n".join(paragraphs)
        self.buf.set_text(text)
        self._para_base = []
        off = 0
        for p in paragraphs:
            self._para_base.append(off)
            off += len(p) + 2
        self._starts = [self._abs(s)[0] for s in segments]

    def _abs(self, seg):
        base = self._para_base[seg.para]
        return base + seg.start, base + seg.end

    def set_annotation(self, i, ann):
        self._annotations[i] = ann
        if ann.speaker != NARRATOR and i < len(self._segments):
            name = ann.speaker
            tag = self._speaker_tags.get(name)
            if tag is None:
                tag = self.buf.create_tag("spk-" + name,
                                          foreground=speaker_color(name))
                self._speaker_tags[name] = tag
            a, b = self._abs(self._segments[i])
            self.buf.apply_tag(tag, self.buf.get_iter_at_offset(a),
                               self.buf.get_iter_at_offset(b))

    def clear_speaker_tag(self, i):
        if i >= len(self._segments):
            return
        a, b = self._abs(self._segments[i])
        for tag in self._speaker_tags.values():
            self.buf.remove_tag(tag, self.buf.get_iter_at_offset(a),
                                self.buf.get_iter_at_offset(b))

    # ---- highlight ----------------------------------------------------------
    def set_current(self, i):
        if self._current >= 0 and self._current < len(self._segments):
            a, b = self._abs(self._segments[self._current])
            self.buf.remove_tag(self._tag_current, self.buf.get_iter_at_offset(a),
                                self.buf.get_iter_at_offset(b))
        self._current = i
        if 0 <= i < len(self._segments):
            a, b = self._abs(self._segments[i])
            self.buf.apply_tag(self._tag_current, self.buf.get_iter_at_offset(a),
                               self.buf.get_iter_at_offset(b))
            if time.monotonic() - self._user_scrolled_at > 3.0:
                self._scroll_to(a)

    def _scroll_to(self, offset):
        it = self.buf.get_iter_at_offset(offset)
        self._autoscroll_at = time.monotonic()
        self.view.scroll_to_iter(it, 0.0, True, 0.0, 0.33)

    def _on_scroll(self, _adj):
        # scroll_to_iter moves the adjustment asynchronously; ignore the
        # adjustment changes it causes so autoscroll does not disable itself.
        if time.monotonic() - self._autoscroll_at > 0.5:
            self._user_scrolled_at = time.monotonic()

    # ---- interaction ----------------------------------------------------------
    def _segment_at(self, x, y):
        bx, by = self.view.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, x, y)
        res = self.view.get_iter_at_location(bx, by)
        it = res[1] if isinstance(res, tuple) else res
        if it is None:
            return None
        off = it.get_offset()
        idx = bisect.bisect_right(self._starts, off) - 1
        if idx < 0:
            return None
        a, b = self._abs(self._segments[idx])
        return idx if a <= off <= b else None

    def _on_button(self, _view, event):
        i = self._segment_at(int(event.x), int(event.y))
        if i is None:
            return False
        if event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
            if self.on_seek:
                self.on_seek(i)
            return True
        if event.button == 3:
            self._popup_menu(i, event)
            return True
        return False

    def _on_tooltip(self, _view, x, y, _kb, tooltip):
        i = self._segment_at(x, y)
        if i is None:
            return False
        ann = self._annotations.get(i)
        if ann is None:
            return False
        tooltip.set_text("%s · %s (%.1f)" % (ann.speaker, ann.emotion, ann.energy))
        return True

    def _popup_menu(self, i, event):
        menu = Gtk.Menu()
        sub_s = Gtk.Menu()
        for name in [NARRATOR] + sorted(self.character_names()):
            item = Gtk.MenuItem(label=name)
            item.connect("activate", lambda _w, n=name: self.on_reassign
                         and self.on_reassign(i, n))
            sub_s.append(item)
        m1 = Gtk.MenuItem(label="Speaker")
        m1.set_submenu(sub_s)
        menu.append(m1)

        sub_e = Gtk.Menu()
        for emo in EMOTION_IDS:
            item = Gtk.MenuItem(label=emo)
            item.connect("activate", lambda _w, e=emo: self.on_change_emotion
                         and self.on_change_emotion(i, e))
            sub_e.append(item)
        m2 = Gtk.MenuItem(label="Emotion")
        m2.set_submenu(sub_e)
        menu.append(m2)

        m3 = Gtk.MenuItem(label="Re-render line")
        m3.connect("activate", lambda _w: self.on_rerender and self.on_rerender(i))
        menu.append(m3)

        menu.show_all()
        menu.popup_at_pointer(event)
