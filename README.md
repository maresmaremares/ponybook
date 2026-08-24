# Ponybook

An audiobook reader that actually acts out the book. It runs on your own
machine: point it at an epub and it works out who's talking on every line,
gives each character their own voice from a 58-voice pony/TF2 TTS model,
picks an emotion per line, and reads the thing to you while highlighting
where you are.

Built it because commercial audiobooks of fanfic don't exist, and
single-voice TTS gets old fast when a story has six characters arguing.

## What it does

Import an epub, txt, pdf, or a fimfiction URL. An LLM does one pass over
the whole book up front and tags every line with a speaker, an emotion,
an energy level and a delivery strength. Characters get cast
automatically: Twilight gets Twilight, and for anyone who isn't a pony
the LLM reads their dialogue and picks whichever voice fits — a gruff
one, a smug one, a kid. Everyone gets a different voice. You can override
any of it.

After that it's just an audiobook player, except:

- It renders ahead of you constantly, and keeps filling the rest of the
  book in the background whenever you're not actively listening. Books
  you've had open a while are usually done before you get to them.
- "Continue" means the furthest line you've actually *listened* to, in
  order. Clicking around the book doesn't move it. Reading position syncs
  across devices instantly, so the phone knows where the desktop left off.
- Don't like a take? Regenerate that sentence, that paragraph, or from
  any word onward. Same text, new performance.
- Finished books bake into a chaptered .m4b you can hand to anyone.
- There's a virtual-mic mode, if you want a Discord call to hear it.
- Speed, gap-between-lines, per-character text colours, three highlight
  styles.

Phone support is an Android app (thin WebView client with proper
background playback and lockscreen controls) or just the browser.

## How it's put together

Three parts:

    phone / browser  ──>  Ponybook web server (:8765)
                              ├── LLM for annotation + casting  (any OpenAI-compatible endpoint)
                              └── TTS server (:8000)            (tts-server/, needs the GPU)

The TTS server is the only heavy piece — it wants an NVIDIA card with
~9-12 GB free on the default preset (there are lighter ones down to about
7 GB). The web server is plain Python and does nothing expensive. The LLM
can be OpenAI, OpenRouter, or something local like ollama; it's only used
for annotation, and only once per book. Without one, the whole book is
read straight by the narrator voice.

There's also a GTK desktop app (`run.sh`) sharing the same library, if
you'd rather not use a browser.

## Setup

```sh
git clone https://github.com/maresmaremares/ponybook ponybook && cd ponybook

# TTS server: venv, deps, and ~13 GB of model weights. Takes a while.
cd tts-server && ./setup.sh
./run_server.sh --host 0.0.0.0 --port 8000 &
cd ..

# the app itself
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run_web.sh --host 0.0.0.0 --port 8765
```

Open `http://localhost:8765`, put your LLM endpoint in settings, import
something, hit play. First render of a line takes a few seconds; after
that it's cached forever.

More detail in [docs/SERVER.md](docs/SERVER.md) (systemd units, presets,
VRAM, pronunciation tuning), [docs/PHONE.md](docs/PHONE.md) (the APK,
finding your LAN address, VPN if you want it off-network), and
[docs/VOICES.md](docs/VOICES.md) (the full voice list).

## Things worth knowing

- **No authentication.** None. Keep it on your LAN or a VPN — don't
  port-forward it.
- Fimfiction hides behind Cloudflare; if the URL import fails, hit
  Download → EPUB in your browser and import the file.
- PDFs are best-effort. Text layout is a lie and every PDF lies
  differently.
- The idle renderer will happily use your GPU all night. It backs off
  while a game is running (TF2 by default, configurable) and while you're
  actually listening.

## Credits

The TTS model is a fan fine-tune of
[ZDisket/MOSS-TTS-PNY](https://huggingface.co/ZDisket/MOSS-TTS-PNY),
which is built on OpenMOSS's MOSS-TTS. Weights live
[here](https://huggingface.co/ifuckinglovemares/ponybook-tts) and are
fetched by `tts-server/download_model.py`.

Voices are trained on show and game audio, so: personal use, don't sell
anything with them. Code is MIT (see LICENSE). Fan project, not
affiliated with anybody.
