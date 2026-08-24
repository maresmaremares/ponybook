"""Entry point: GUI by default, plus CLI smoke commands."""

import argparse
import logging
import sys


def main():
    ap = argparse.ArgumentParser(prog="bookvoice",
                                 description="Audiobook reader for moss-tts")
    ap.add_argument("--import", dest="imp", metavar="SOURCE",
                    help="import a book (path or fimfiction URL) and exit")
    ap.add_argument("--dump-segments", nargs=2, metavar=("BOOK_ID", "CH"),
                    help="print the segments of one chapter and exit")
    ap.add_argument("--say", metavar="TEXT", help="synthesize one line and exit")
    ap.add_argument("--speaker", type=int, default=31)
    ap.add_argument("--book", metavar="BOOK_ID", help="open this book at start")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")

    from . import config, library
    cfg = config.load()

    if args.imp:
        bid = library.import_book(cfg, args.imp)
        book = library.load_book(cfg, bid)
        print("imported %s: %r, %d chapters"
              % (bid, book["title"], len(book["chapters"])))
        return

    if args.dump_segments:
        bid, ch = args.dump_segments
        doc = library.load_chapter(cfg, bid, int(ch))
        for s in doc.segments:
            print("%4d p%-3d [%s] %s" % (s.i, s.para, s.kind[:4], s.text))
        return

    if args.say:
        from pathlib import Path

        from .core.model import RenderSpec
        from .core.tts_client import TTSClient
        spec = RenderSpec(args.say, args.speaker, 0, 0.4, 1.0,
                          cfg["audio_temperature"])
        out = Path("say.wav")
        dur = TTSClient(cfg["tts_url"]).synth(spec, out)
        print("wrote %s (%.2fs)" % (out, dur))
        return

    from .app import App
    App(open_book_id=args.book).run()


if __name__ == "__main__":
    sys.exit(main())
