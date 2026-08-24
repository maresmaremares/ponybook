"""Application controller: wires the UI to the core pipeline."""

import json
import logging
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from . import config, library  # noqa: E402
from .core.annotate import Annotator, LLMClient  # noqa: E402
from .core.casting import CastingStore  # noqa: E402
from .core.model import (EMOTION_IDS, STRENGTH_MAX, Annotation,  # noqa: E402
                         RenderSpec, canon_emotion)
from .core.player import Player  # noqa: E402
from .core.synth import SynthScheduler  # noqa: E402
from .core.tts_client import TTSClient  # noqa: E402
from .ui.casting_dialog import CastingDialog  # noqa: E402
from .ui.library_view import LibraryView  # noqa: E402
from .ui.settings_dialog import SettingsDialog  # noqa: E402
from .ui.window import MainWindow  # noqa: E402

log = logging.getLogger("bookvoice.app")


class App:
    def __init__(self, open_book_id: str | None = None):
        self.cfg = config.load()
        self.tts = TTSClient(self.cfg["tts_url"])
        self.speakers: list[dict] = []
        self.llm: LLMClient | None = None
        self._build_llm()

        self.book = None
        self.book_id = None
        self.chapter = None
        self.ch_idx = -1
        self.annotations: dict[int, Annotation] = {}
        self.scheduler: SynthScheduler | None = None
        self.player: Player | None = None
        self.annotator: Annotator | None = None
        self.casting: CastingStore | None = None
        self.directive = ""
        self._last_pos_save = 0.0
        self._volume = 1.0

        self.win = MainWindow()
        self.libview = LibraryView(self.open_book, self._import_file_dialog,
                                   self._import_url)
        self.win.stack.add_named(self.libview, "library")
        self._connect_signals()
        self.win.show_all()
        self.win.infobar.hide()
        self.win.stack.set_visible_child_name("library")
        self.libview.set_books(library.list_books(self.cfg))

        threading.Thread(target=self._fetch_speakers, daemon=True).start()
        threading.Thread(target=library.prune_cache, args=(self.cfg,),
                         daemon=True).start()
        if open_book_id:
            self.open_book(open_book_id)

    # ---- setup ------------------------------------------------------------------
    def _build_llm(self):
        llm_cfg = self.cfg["llm"]
        enabled = bool(llm_cfg["api_key"]) or "openai.com" not in llm_cfg["base_url"]
        self.llm = (LLMClient(llm_cfg["base_url"], llm_cfg["api_key"],
                              llm_cfg["model"]) if enabled else None)

    def _fetch_speakers(self):
        try:
            self.speakers = self.tts.speakers()
            log.info("fetched %d speakers", len(self.speakers))
        except Exception as e:  # noqa: BLE001
            GLib.idle_add(self.win.show_info, "cannot reach the TTS server: %s" % e)

    def _connect_signals(self):
        w = self.win
        w.connect("delete-event", self._on_quit)
        w.connect("key-press-event", self._on_key)
        w.back_btn.connect("clicked", lambda _b: self._go_library())
        w.settings_btn.connect("clicked", self._open_settings)
        w.casting_btn.connect("clicked", self._open_casting)
        w.delivery_btn.connect("clicked", self._open_delivery)
        w.reannotate_btn.connect("clicked", self._reannotate)
        w.play_btn.connect("clicked", lambda _b: self.player and self.player.toggle())
        w.prev_btn.connect("clicked", lambda _b: self.player and self.player.step(-1))
        w.next_btn.connect("clicked", lambda _b: self.player and self.player.step(1))
        w.volume.connect("value-changed", self._on_volume)
        w.gap_scale.set_value(self.cfg.get("line_gap", 0.0))
        w.gap_scale.connect("value-changed", self._on_gap)
        w.chapter_view.connect("row-activated", self._on_chapter_row)

        r = w.reader
        r.on_seek = lambda i: self.player and self.player.seek(i)
        r.on_reassign = self._reassign
        r.on_change_emotion = self._change_emotion
        r.on_rerender = lambda i: self.scheduler and self.scheduler.invalidate(i)
        r.character_names = lambda: self.casting.known_names() if self.casting else []

    # ---- library / import ---------------------------------------------------------
    def _go_library(self):
        self._save_position(force=True)
        self.libview.set_books(library.list_books(self.cfg))
        self.win.stack.set_visible_child_name("library")
        if self.player:
            self.player.pause()

    def _import_file_dialog(self):
        dlg = Gtk.FileChooserDialog(title="Import a book", transient_for=self.win,
                                    action=Gtk.FileChooserAction.OPEN)
        dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL,
                        "Import", Gtk.ResponseType.OK)
        f = Gtk.FileFilter()
        f.set_name("Books (epub, txt, pdf)")
        for pat in ("*.epub", "*.txt", "*.text", "*.md", "*.pdf"):
            f.add_pattern(pat)
        dlg.add_filter(f)
        if dlg.run() == Gtk.ResponseType.OK:
            path = dlg.get_filename()
            dlg.destroy()
            self._import_source(path)
        else:
            dlg.destroy()

    def _import_url(self, url: str):
        if url:
            self._import_source(url)

    def _import_source(self, source: str):
        self.libview.set_status("Importing…")

        def worker():
            try:
                bid = library.import_book(self.cfg, source)
            except Exception as e:  # noqa: BLE001
                log.exception("import")
                GLib.idle_add(self.libview.set_status, "Import failed: %s" % e)
                return
            GLib.idle_add(self.libview.set_status, "")
            GLib.idle_add(self.open_book, bid)
        threading.Thread(target=worker, daemon=True).start()

    # ---- book lifecycle ---------------------------------------------------------------
    def open_book(self, book_id: str):
        try:
            self.book = library.load_book(self.cfg, book_id)
        except (OSError, ValueError) as e:
            self.libview.set_status("cannot open the book: %s" % e)
            return
        self._teardown_book()
        self.book_id = book_id
        self.directive = library.load_directive(self.cfg, book_id)
        self.casting = CastingStore(library.casting_path(self.cfg, book_id),
                                    self.cfg["narrator_voice_id"],
                                    self.cfg["default_voice_id"])
        self.scheduler = SynthScheduler(self.tts,
                                        library.cache_dir(self.cfg, book_id),
                                        max_inflight=self.cfg["max_inflight"],
                                        prefetch=self.cfg["prefetch_segments"])
        self.scheduler.on_error = lambda m: GLib.idle_add(self.win.show_info, m)
        self.player = Player(self.scheduler)
        self.player.on_cursor = lambda i: GLib.idle_add(self._on_cursor, i)
        self.player.on_state = lambda s: GLib.idle_add(self._on_state, s)
        self.player.on_buffering = lambda b: GLib.idle_add(self._on_buffering, b)
        self.player.on_chapter_end = lambda: GLib.idle_add(self._on_chapter_end)
        self.player.on_played = lambda i: GLib.idle_add(self._on_played, i)
        if self.llm:
            self.annotator = Annotator(self.llm, lambda: self.casting.known_names(),
                                       get_directive=lambda: self.directive)
            self.annotator.on_new_characters = self._on_new_characters
            self.annotator.on_lines = self._on_lines
            self.annotator.on_progress = (
                lambda b, c, d, t: GLib.idle_add(self._on_ann_progress, b, c, d, t))
            self.annotator.on_done = (
                lambda b, c, f: GLib.idle_add(self._on_ann_done, b, c, f))

        self.win.header.set_title(self.book["title"])
        self.win.chapter_store.clear()
        for ch in self.book["chapters"]:
            self.win.chapter_store.append([ch["idx"], ch["title"], ""])
        pos = library.load_position(self.cfg, book_id)
        self._volume = float(pos.get("volume", 1.0))
        self.win.volume.set_value(self._volume)
        self.player.set_volume(self._volume)
        self.player.set_gap(self.cfg.get("line_gap", 0.0))
        self.win.stack.set_visible_child_name("reader")
        start_ch = min(pos.get("chapter", 0), len(self.book["chapters"]) - 1)
        self.load_chapter(start_ch, pos.get("segment", 0))
        if self.llm:
            self._queue_whole_book(book_id, start_ch)

    def _queue_whole_book(self, book_id: str, start_ch: int):
        """Scan every chapter up front so the metadata exists before reading
        reaches it. Runs once per book; finished chapters cost nothing."""
        n = len(self.book["chapters"])
        order = list(range(start_ch + 1, n)) + list(range(0, start_ch))

        def worker():
            for idx in order:
                if book_id != self.book_id or not self.annotator:
                    return
                try:
                    path = library.annotation_path(self.cfg, book_id, idx)
                    ch = library.load_chapter(self.cfg, book_id, idx)
                    if Annotator.load_cached(path, ch.segments, self.llm.model,
                                             self.directive) is not None:
                        GLib.idle_add(self._set_chapter_status, idx, "✓")
                        continue
                    self.annotator.submit(book_id, idx, ch.segments, path)
                except Exception:  # noqa: BLE001
                    log.exception("queue chapter %d", idx)
        threading.Thread(target=worker, daemon=True, name="book-scan").start()

    def _teardown_book(self):
        if self.player:
            self.player.stop()
        if self.scheduler:
            self.scheduler.stop()
        if self.annotator:
            self.annotator.stop()
        self.player = self.scheduler = self.annotator = None

    def load_chapter(self, idx: int, seg: int = 0, autoplay: bool = False):
        self.chapter = library.load_chapter(self.cfg, self.book_id, idx)
        self.ch_idx = idx
        self.annotations = {}
        n = len(self.chapter.segments)
        self.scheduler.load_chapter(n)
        self.win.reader.load_chapter(self.chapter.paragraphs, self.chapter.segments)
        self.player.load_chapter(self.chapter.segments, min(seg, max(0, n - 1)))
        self.win.chapter_view.get_selection().select_path(str(idx))
        self.win.ann_label.set_text("")

        if self.llm:
            path = library.annotation_path(self.cfg, self.book_id, idx)
            self.annotator.priority_key = (self.book_id, idx)
            cached = Annotator.load_cached(path, self.chapter.segments,
                                           self.llm.model, self.directive)
            if cached:
                self._apply_lines(cached)
                self._set_chapter_status(idx, "✓")
            else:
                # Apply whatever the background scan already produced, then
                # put this chapter at the head of the queue.
                partial = Annotator.load_partial(path, self.chapter.segments,
                                                 self.llm.model, self.directive)
                if partial:
                    self._apply_lines(partial)
                self.win.ann_label.set_text("Annotating…")
                self.annotator.submit(self.book_id, idx, self.chapter.segments,
                                      path, front=True)
        else:
            self._apply_lines({s.i: Annotation() for s in self.chapter.segments})
        if autoplay:
            self.player.play()

    # ---- annotation plumbing ------------------------------------------------------
    def _spec(self, seg, ann: Annotation) -> RenderSpec:
        vid, mult = self.casting.resolve(ann.speaker)
        strength = min(STRENGTH_MAX,
                       (ann.strength if ann.strength is not None else 1.0) * mult)
        return RenderSpec(seg.text, vid, EMOTION_IDS[canon_emotion(ann.emotion)],
                          ann.energy, strength, self.cfg["audio_temperature"])

    def _apply_lines(self, lines: dict[int, Annotation], ch_idx: int | None = None):
        if ch_idx is not None and ch_idx != self.ch_idx:
            return  # a chapter switch raced this batch
        segs = self.chapter.segments
        for i, ann in lines.items():
            if i >= len(segs):
                continue
            self.annotations[i] = ann
            self.scheduler.update_spec(i, self._spec(segs[i], ann))

        def ui():
            for i, ann in lines.items():
                if i < len(segs):
                    self.win.reader.set_annotation(i, ann)
            return False
        GLib.idle_add(ui)

    def _on_new_characters(self, names, context):
        # Runs on the annotator thread; casting may call the LLM.
        try:
            if not self.speakers:
                self.speakers = self.tts.speakers()
            self.casting.auto_cast(names, context, self.speakers, self.llm)
        except Exception:  # noqa: BLE001
            log.exception("auto_cast")

    def _on_lines(self, book_id, ch_idx, lines):
        if book_id == self.book_id and ch_idx == self.ch_idx:
            self._apply_lines(lines, ch_idx)

    def _on_ann_progress(self, book_id, ch_idx, done, total):
        if book_id == self.book_id and ch_idx == self.ch_idx:
            self.win.ann_label.set_text("Annotating… %d/%d" % (done, total))
        self._set_chapter_status(ch_idx, "…")

    def _on_ann_done(self, book_id, ch_idx, failed):
        if book_id == self.book_id and ch_idx == self.ch_idx:
            self.win.ann_label.set_text("annotation fell back to narration"
                                        if failed else "")
        self._set_chapter_status(ch_idx, "!" if failed else "✓")

    def _set_chapter_status(self, idx, status):
        for row in self.win.chapter_store:
            if row[0] == idx:
                row[2] = status
                break

    # ---- per-line edits -----------------------------------------------------------
    def _edit_annotation(self, i, **changes):
        ann = self.annotations.get(i)
        if ann is None or self.chapter is None:
            return
        for k, v in changes.items():
            setattr(ann, k, v)
        ann.fallback = False
        self.win.reader.clear_speaker_tag(i)
        self._apply_lines({i: ann})
        self._persist_edit(i, ann)

    def _reassign(self, i, name):
        self._edit_annotation(i, speaker=name)

    def _change_emotion(self, i, emotion):
        self._edit_annotation(i, emotion=canon_emotion(emotion))

    def _persist_edit(self, i, ann: Annotation):
        path = library.annotation_path(self.cfg, self.book_id, self.ch_idx)
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        for e in data.get("lines", []):
            if e.get("i") == i:
                e.update(ann.to_json())
                break
        path.write_text(json.dumps(data))

    # ---- player callbacks -------------------------------------------------------------
    def _on_cursor(self, i):
        self.win.reader.set_current(i)
        n = len(self.chapter.segments) if self.chapter else 0
        self.win.pos_label.set_text("Ch %d · %d/%d" % (self.ch_idx + 1,
                                                       min(i + 1, n), n))
        ann = self.annotations.get(i)
        self.win.speaker_label.set_text(
            "%s · %s" % (ann.speaker, ann.emotion) if ann else "")
        self._save_position()

    def _on_played(self, i):
        """A segment finished naturally: advance the shared furthest mark."""
        if self.book and self.book_id:
            try:
                library.advance_furthest(self.cfg, self.book_id, self.book,
                                         self.ch_idx, i)
            except Exception:  # noqa: BLE001
                log.exception("advance furthest")

    def _on_state(self, state):
        self.win.set_play_icon(state == "playing")
        if state == "paused":
            self._save_position(force=True)

    def _on_buffering(self, active):
        if active:
            self.win.spinner.start()
        else:
            self.win.spinner.stop()
            self.win.hide_info()

    def _on_chapter_end(self):
        if self.ch_idx + 1 < len(self.book["chapters"]):
            self.load_chapter(self.ch_idx + 1, 0, autoplay=True)
        else:
            self._save_position(force=True)

    def _on_chapter_row(self, _view, path, _col):
        idx = self.win.chapter_store[path][0]
        if idx != self.ch_idx:
            self.load_chapter(idx, 0)

    def _on_volume(self, _btn, value):
        self._volume = value
        if self.player:
            self.player.set_volume(value)

    def _on_gap(self, scale):
        v = round(scale.get_value(), 1)
        self.cfg["line_gap"] = v
        config.save(self.cfg)
        if self.player:
            self.player.set_gap(v)

    def _save_position(self, force=False):
        now = time.monotonic()
        if not force and now - self._last_pos_save < 5:
            return
        self._last_pos_save = now
        if self.book_id and self.player:
            library.save_position(self.cfg, self.book_id, self.ch_idx,
                                  self.player.cursor, self._volume)

    # ---- dialogs ---------------------------------------------------------------------
    def _open_settings(self, _b):
        def on_save():
            config.save(self.cfg)
            self.tts.base_url = self.cfg["tts_url"].rstrip("/")
            self._build_llm()
            if self.scheduler:
                self.scheduler.prefetch = self.cfg["prefetch_segments"]
        SettingsDialog(self.win, self.cfg, on_save)

    def _open_casting(self, _b):
        if not self.casting:
            return
        counts: dict[str, int] = {}
        for ann in self.annotations.values():
            counts[ann.speaker] = counts.get(ann.speaker, 0) + 1

        def on_changed():
            # Re-derive every spec: cast changes alter cache keys naturally.
            if self.chapter:
                self._apply_lines(dict(self.annotations))
        CastingDialog(self.win, self.casting, self.speakers, counts,
                      self.tts, self.cfg["audio_temperature"], on_changed)

    def _open_delivery(self, _b):
        if not self.book_id:
            return
        dlg = Gtk.Dialog(title="Delivery direction", transient_for=self.win,
                         modal=True)
        dlg.set_default_size(520, -1)
        box = dlg.get_content_area()
        box.set_spacing(8)
        for m in ("margin_start", "margin_end", "margin_top", "margin_bottom"):
            setattr(box.props, m, 12)
        lbl = Gtk.Label(xalign=0, wrap=True, label=(
            "Tell the narrator how to read this book. The LLM biases every "
            "line's emotion, energy, and strength toward it.\n"
            "Examples: \"slower and more methodical, like a bedtime story\" · "
            "\"energetic radio-drama delivery\" · \"flat and deadpan\".\n"
            "Applying re-annotates the whole book (one-time LLM cost)."))
        box.pack_start(lbl, False, False, 0)
        entry = Gtk.Entry(text=self.directive, hexpand=True,
                          placeholder_text="empty = default delivery")
        box.pack_start(entry, False, False, 0)
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dlg.add_button("Apply", Gtk.ResponseType.OK)
        dlg.show_all()
        if dlg.run() == Gtk.ResponseType.OK:
            new = entry.get_text().strip()
            dlg.destroy()
            if new != self.directive:
                self.directive = new
                library.save_directive(self.cfg, self.book_id, new)
                if self.llm:
                    cur = self.player.cursor if self.player else 0
                    self.load_chapter(self.ch_idx, cur)
                    self._queue_whole_book(self.book_id, self.ch_idx)
        else:
            dlg.destroy()

    def _reannotate(self, _b):
        if not (self.book_id and self.llm and self.annotator):
            return
        dlg = Gtk.MessageDialog(transient_for=self.win, modal=True,
                                message_type=Gtk.MessageType.QUESTION,
                                buttons=Gtk.ButtonsType.OK_CANCEL,
                                text="Reannotate the whole book?")
        dlg.format_secondary_text(
            "This throws away every speaker/emotion annotation and runs the "
            "LLM again. Rendered audio for unchanged lines is kept.")
        ok = dlg.run() == Gtk.ResponseType.OK
        dlg.destroy()
        if not ok:
            return
        library.invalidate_annotations(self.cfg, self.book_id)
        self.annotator.epoch += 1  # a running job restarts from the blank cache
        cur = self.player.cursor if self.player else 0
        self.load_chapter(self.ch_idx, cur)
        self._queue_whole_book(self.book_id, self.ch_idx)

    # ---- misc ------------------------------------------------------------------------
    def _on_key(self, _w, event):
        if isinstance(self.win.get_focus(), Gtk.Entry):
            return False
        if self.win.stack.get_visible_child_name() != "reader" or not self.player:
            return False
        if event.keyval == Gdk.KEY_space:
            self.player.toggle()
            return True
        if event.keyval == Gdk.KEY_Left:
            self.player.step(-1)
            return True
        if event.keyval == Gdk.KEY_Right:
            self.player.step(1)
            return True
        return False

    def _on_quit(self, *_a):
        self._save_position(force=True)
        self._teardown_book()
        Gtk.main_quit()
        return False

    def run(self):
        Gtk.main()
