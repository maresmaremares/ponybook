"""Application settings dialog."""

import threading

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402


class SettingsDialog(Gtk.Dialog):
    def __init__(self, parent, cfg, on_save):
        super().__init__(title="Settings", transient_for=parent, modal=True)
        self.cfg = cfg
        self.on_save = on_save
        self.set_default_size(520, -1)

        grid = Gtk.Grid(column_spacing=10, row_spacing=8, margin_start=12,
                        margin_end=12, margin_top=12, margin_bottom=12)
        self.get_content_area().pack_start(grid, True, True, 0)
        r = 0

        def add(label, widget, extra=None):
            nonlocal r
            grid.attach(Gtk.Label(label=label, xalign=1), 0, r, 1, 1)
            grid.attach(widget, 1, r, 1, 1)
            if extra:
                grid.attach(extra, 2, r, 1, 1)
            r += 1
            return widget

        self.tts_url = add("TTS server URL", Gtk.Entry(text=cfg["tts_url"], hexpand=True),
                           self._test_button(self._test_tts))
        self.llm_base = add("LLM base URL", Gtk.Entry(text=cfg["llm"]["base_url"],
                                                      hexpand=True),
                            self._test_button(self._test_llm))
        self.llm_key = add("LLM API key", Gtk.Entry(text=cfg["llm"]["api_key"],
                                                    visibility=False, hexpand=True))
        self.llm_model = add("LLM model", Gtk.Entry(text=cfg["llm"]["model"]))

        self.prefetch = add("Prefetch segments",
                            Gtk.SpinButton.new_with_range(2, 64, 1))
        self.prefetch.set_value(cfg["prefetch_segments"])
        self.temperature = add("Audio temperature",
                               Gtk.SpinButton.new_with_range(0.1, 1.5, 0.05))
        self.temperature.set_value(cfg["audio_temperature"])
        self.cache_cap = add("Cache cap (MB)",
                             Gtk.SpinButton.new_with_range(256, 65536, 256))
        self.cache_cap.set_value(cfg["cache_cap_mb"])

        self.status = Gtk.Label(label="", xalign=0)
        grid.attach(self.status, 0, r, 3, 1)

        self.add_button("Cancel", Gtk.ResponseType.CANCEL)
        self.add_button("Save", Gtk.ResponseType.OK)
        self.connect("response", self._on_response)
        self.show_all()

    def _test_button(self, cb):
        b = Gtk.Button(label="Test")
        b.connect("clicked", cb)
        return b

    def _set_status(self, text):
        self.status.set_text(text)
        return False

    def _test_tts(self, _b):
        url = self.tts_url.get_text().strip().rstrip("/")

        def worker():
            try:
                from ..core.tts_client import TTSClient
                h = TTSClient(url).health()
                GLib.idle_add(self._set_status,
                              "TTS ok: %d speakers, %d Hz" %
                              (h.get("num_speakers", 0), h.get("sample_rate", 0)))
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._set_status, "TTS error: %s" % e)
        threading.Thread(target=worker, daemon=True).start()

    def _test_llm(self, _b):
        base = self.llm_base.get_text().strip()
        key = self.llm_key.get_text().strip()
        model = self.llm_model.get_text().strip()

        def worker():
            from ..core.annotate import LLMClient
            err = LLMClient(base, key, model, timeout=30).test()
            GLib.idle_add(self._set_status, "LLM ok" if err is None
                          else "LLM error: %s" % err)
        threading.Thread(target=worker, daemon=True).start()

    def _on_response(self, _d, resp):
        if resp == Gtk.ResponseType.OK:
            self.cfg["tts_url"] = self.tts_url.get_text().strip().rstrip("/")
            self.cfg["llm"]["base_url"] = self.llm_base.get_text().strip()
            self.cfg["llm"]["api_key"] = self.llm_key.get_text().strip()
            self.cfg["llm"]["model"] = self.llm_model.get_text().strip()
            self.cfg["prefetch_segments"] = int(self.prefetch.get_value())
            self.cfg["audio_temperature"] = round(self.temperature.get_value(), 3)
            self.cfg["cache_cap_mb"] = int(self.cache_cap.get_value())
            if self.on_save:
                self.on_save()
        self.destroy()
