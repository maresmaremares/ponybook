"""Main window: widgets only. The App controller wires the behavior."""

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: E402

from .reader_view import ReaderView  # noqa: E402


class MainWindow(Gtk.Window):
    def __init__(self):
        super().__init__(title="Ponybook")
        self.set_default_size(1100, 780)

        self.header = Gtk.HeaderBar(show_close_button=True, title="Ponybook")
        self.set_titlebar(self.header)
        self.back_btn = Gtk.Button.new_from_icon_name(
            "go-previous-symbolic", Gtk.IconSize.BUTTON)
        self.back_btn.set_tooltip_text("Library")
        self.header.pack_start(self.back_btn)
        self.casting_btn = Gtk.Button(label="Casting")
        self.header.pack_end(self.casting_btn)
        self.delivery_btn = Gtk.Button(label="Delivery")
        self.header.pack_end(self.delivery_btn)
        self.reannotate_btn = Gtk.Button(label="Reannotate")
        self.reannotate_btn.set_tooltip_text(
            "Throw away all speaker/emotion annotations and run the LLM again")
        self.header.pack_end(self.reannotate_btn)
        self.settings_btn = Gtk.Button.new_from_icon_name(
            "preferences-system-symbolic", Gtk.IconSize.BUTTON)
        self.header.pack_end(self.settings_btn)
        self.ann_label = Gtk.Label(label="")
        self.header.pack_end(self.ann_label)

        self.stack = Gtk.Stack()
        self.add(self.stack)

        # Reader page ---------------------------------------------------------
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        self.infobar = Gtk.InfoBar(message_type=Gtk.MessageType.WARNING,
                                   show_close_button=True)
        self.info_label = Gtk.Label(label="")
        self.infobar.get_content_area().add(self.info_label)
        self.infobar.set_no_show_all(True)
        self.infobar.connect("response", lambda bar, _r: bar.hide())
        page.pack_start(self.infobar, False, False, 0)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, position=240)
        self.chapter_store = Gtk.ListStore(int, str, str)  # idx, title, status
        self.chapter_view = Gtk.TreeView(model=self.chapter_store,
                                         headers_visible=False)
        col = Gtk.TreeViewColumn("Chapter")
        col.set_expand(True)
        col.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
        cell = Gtk.CellRendererText(ellipsize=3)  # PANGO_ELLIPSIZE_END
        col.pack_start(cell, True)
        col.add_attribute(cell, "text", 1)
        dot = Gtk.CellRendererText()
        col2 = Gtk.TreeViewColumn("", dot, text=2)
        col2.set_min_width(28)
        self.chapter_view.append_column(col)
        self.chapter_view.append_column(col2)
        sw = Gtk.ScrolledWindow()
        sw.add(self.chapter_view)
        paned.pack1(sw, False, False)

        self.reader = ReaderView()
        paned.pack2(self.reader, True, False)
        page.pack_start(paned, True, True, 0)

        # Transport bar ---------------------------------------------------------
        bar = Gtk.Box(spacing=6, margin_start=10, margin_end=10,
                      margin_top=6, margin_bottom=6)
        self.prev_btn = Gtk.Button.new_from_icon_name(
            "media-skip-backward-symbolic", Gtk.IconSize.BUTTON)
        self.play_btn = Gtk.Button.new_from_icon_name(
            "media-playback-start-symbolic", Gtk.IconSize.BUTTON)
        self.next_btn = Gtk.Button.new_from_icon_name(
            "media-skip-forward-symbolic", Gtk.IconSize.BUTTON)
        for b in (self.prev_btn, self.play_btn, self.next_btn):
            bar.pack_start(b, False, False, 0)
        self.spinner = Gtk.Spinner()
        bar.pack_start(self.spinner, False, False, 4)
        self.pos_label = Gtk.Label(label="")
        bar.pack_start(self.pos_label, False, False, 8)
        self.speaker_label = Gtk.Label(label="", xalign=0)
        self.speaker_label.get_style_context().add_class("dim-label")
        bar.pack_start(self.speaker_label, True, True, 8)
        self.volume = Gtk.VolumeButton()
        self.volume.set_value(1.0)
        bar.pack_end(self.volume, False, False, 0)
        self.gap_scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, 0.0, 3.0, 0.1)
        self.gap_scale.set_size_request(120, -1)
        self.gap_scale.set_draw_value(False)
        self.gap_scale.set_tooltip_text("Extra pause between lines (seconds)")
        bar.pack_end(self.gap_scale, False, False, 0)
        gap_lbl = Gtk.Label(label="gap")
        gap_lbl.get_style_context().add_class("dim-label")
        bar.pack_end(gap_lbl, False, False, 0)
        page.pack_start(bar, False, False, 0)

        self.stack.add_named(page, "reader")

    def set_play_icon(self, playing: bool):
        icon = ("media-playback-pause-symbolic" if playing
                else "media-playback-start-symbolic")
        self.play_btn.set_image(
            Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.BUTTON))

    def show_info(self, text: str):
        self.info_label.set_text(text)
        self.infobar.show()
        self.info_label.show()

    def hide_info(self):
        self.infobar.hide()
