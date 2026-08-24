"""Start page: recent books, file import, URL import."""

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: E402


class LibraryView(Gtk.Box):
    def __init__(self, on_open_book, on_import_path, on_import_url):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                         margin_start=48, margin_end=48, margin_top=32,
                         margin_bottom=32)
        self.on_open_book = on_open_book

        title = Gtk.Label(xalign=0)
        title.set_markup("<span size='x-large' weight='bold'>BookVoice</span>")
        self.pack_start(title, False, False, 0)

        row = Gtk.Box(spacing=8)
        open_btn = Gtk.Button(label="Import a book file…")
        open_btn.connect("clicked", lambda _b: on_import_path())
        row.pack_start(open_btn, False, False, 0)
        self.url_entry = Gtk.Entry(hexpand=True,
                                   placeholder_text="…or paste a fimfiction URL")
        self.url_entry.connect("activate",
                               lambda e: on_import_url(e.get_text().strip()))
        row.pack_start(self.url_entry, True, True, 0)
        go = Gtk.Button(label="Fetch")
        go.connect("clicked",
                   lambda _b: on_import_url(self.url_entry.get_text().strip()))
        row.pack_start(go, False, False, 0)
        self.pack_start(row, False, False, 0)

        self.status = Gtk.Label(label="", xalign=0)
        self.pack_start(self.status, False, False, 0)

        self.pack_start(Gtk.Label(label="Recent books", xalign=0), False, False, 0)
        sw = Gtk.ScrolledWindow(vexpand=True)
        self.listbox = Gtk.ListBox()
        self.listbox.connect("row-activated", self._on_row)
        sw.add(self.listbox)
        self.pack_start(sw, True, True, 0)

    def set_books(self, books):
        for child in self.listbox.get_children():
            self.listbox.remove(child)
        for b in books:
            row = Gtk.ListBoxRow()
            row.book_id = b["id"]
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                          margin_start=8, margin_end=8, margin_top=6,
                          margin_bottom=6)
            t = Gtk.Label(xalign=0)
            t.set_markup("<b>%s</b>" % self._esc(b["title"]))
            box.pack_start(t, False, False, 0)
            sub = Gtk.Label(
                label="%s · %d chapters" % (b.get("author") or b["source_type"],
                                            len(b["chapters"])), xalign=0)
            sub.get_style_context().add_class("dim-label")
            box.pack_start(sub, False, False, 0)
            row.add(box)
            self.listbox.add(row)
        self.listbox.show_all()

    @staticmethod
    def _esc(s):
        from gi.repository import GLib
        return GLib.markup_escape_text(s or "")

    def _on_row(self, _lb, row):
        self.on_open_book(row.book_id)

    def set_status(self, text):
        self.status.set_text(text)
