"""Character-to-voice casting dialog."""

import threading

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

from ..core.model import NARRATOR, STRENGTH_MAX, RenderSpec  # noqa: E402

PREVIEW_TEXT = "Well, this is the voice you picked for me. How do I sound?"


class CastingDialog(Gtk.Dialog):
    def __init__(self, parent, casting, speakers, line_counts, tts_client,
                 temperature, on_changed):
        super().__init__(title="Casting", transient_for=parent, modal=False)
        self.set_default_size(640, 520)
        self.casting = casting
        self.speakers = speakers
        self.tts_client = tts_client
        self.temperature = temperature
        self.on_changed = on_changed
        self._preview_playbin = None

        box = self.get_content_area()
        sw = Gtk.ScrolledWindow(vexpand=True)
        self.grid = Gtk.Grid(column_spacing=10, row_spacing=6,
                             margin_start=12, margin_end=12,
                             margin_top=12, margin_bottom=12)
        sw.add(self.grid)
        box.pack_start(sw, True, True, 0)

        row = 0
        for col, head in enumerate(("Character", "Lines", "Voice", "Strength", "")):
            lbl = Gtk.Label(label=head, xalign=0)
            lbl.get_style_context().add_class("dim-label")
            self.grid.attach(lbl, col, row, 1, 1)
        row += 1

        row = self._add_row(row, NARRATOR, line_counts.get(NARRATOR, 0),
                            casting.narrator["voice_id"],
                            casting.narrator.get("strength_mult", 1.0))
        for name in sorted(casting.characters):
            e = casting.characters[name]
            row = self._add_row(row, name, line_counts.get(name, 0),
                                e["voice_id"], e.get("strength_mult", 1.0))
        self.add_button("Close", Gtk.ResponseType.CLOSE)
        self.connect("response", lambda *_: self.destroy())
        self.show_all()

    def _add_row(self, row, name, n_lines, voice_id, strength):
        self.grid.attach(Gtk.Label(label=name, xalign=0), 0, row, 1, 1)
        self.grid.attach(Gtk.Label(label=str(n_lines) if n_lines else "–",
                                   xalign=0), 1, row, 1, 1)

        combo = Gtk.ComboBoxText()
        for idx, s in enumerate(self.speakers):
            combo.append_text(s.get("label") or s["name"])
            if s["id"] == voice_id:
                combo.set_active(idx)
        combo.connect("changed", self._on_voice, name)
        self.grid.attach(combo, 2, row, 1, 1)

        spin = Gtk.SpinButton.new_with_range(0.0, STRENGTH_MAX, 0.1)
        spin.set_value(strength)
        spin.connect("value-changed", self._on_strength, name)
        self.grid.attach(spin, 3, row, 1, 1)

        btn = Gtk.Button(label="Preview")
        btn.connect("clicked", self._on_preview, name)
        self.grid.attach(btn, 4, row, 1, 1)
        return row + 1

    def _voice_id_for(self, combo):
        idx = combo.get_active()
        return self.speakers[idx]["id"] if idx >= 0 else None

    def _on_voice(self, combo, name):
        vid = self._voice_id_for(combo)
        if vid is None:
            return
        if name == NARRATOR:
            self.casting.set_narrator_voice(vid)
        else:
            self.casting.set_voice(name, vid, source="user")
        if self.on_changed:
            self.on_changed()

    def _on_strength(self, spin, name):
        self.casting.set_strength(name, spin.get_value())
        if self.on_changed:
            self.on_changed()

    def _on_preview(self, btn, name):
        vid, mult = self.casting.resolve(name)
        btn.set_sensitive(False)

        def worker():
            import tempfile
            from pathlib import Path
            spec = RenderSpec(PREVIEW_TEXT, vid, 0, 0.4,
                              min(STRENGTH_MAX, mult), self.temperature)
            out = Path(tempfile.gettempdir()) / "bookvoice_preview.wav"
            try:
                self.tts_client.synth(spec, out)
                GLib.idle_add(self._play_preview, out)
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(btn.set_tooltip_text, "preview failed: %s" % e)
            GLib.idle_add(btn.set_sensitive, True)

        threading.Thread(target=worker, daemon=True).start()

    def _play_preview(self, path):
        from gi.repository import Gst
        if self._preview_playbin is None:
            self._preview_playbin = Gst.ElementFactory.make("playbin", "preview")
        pb = self._preview_playbin
        pb.set_state(Gst.State.NULL)
        pb.set_property("uri", path.as_uri())
        pb.set_state(Gst.State.PLAYING)
        return False
