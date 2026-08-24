"""Dispatch a path or URL to the right parser."""

from pathlib import Path


def ingest(source: str, workdir=None):
    """Returns (source_type, title, author, chapters)."""
    s = str(source)
    if s.startswith(("http://", "https://")):
        if "fimfiction.net" in s:
            from .fimfiction import parse_fimfiction
            return ("fimfiction", *parse_fimfiction(s, workdir))
        raise ValueError("only fimfiction URLs are supported")
    ext = Path(s).suffix.lower()
    if ext == ".epub":
        from .epub import parse_epub
        return ("epub", *parse_epub(s))
    if ext == ".pdf":
        from .pdf import parse_pdf
        return ("pdf", *parse_pdf(s))
    if ext in (".txt", ".text", ".md", ""):
        from .txt import parse_txt
        return ("txt", *parse_txt(s))
    raise ValueError("unsupported file type: %s" % ext)
