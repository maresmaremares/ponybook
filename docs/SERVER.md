# Server setup

Both servers live on one Linux machine with an NVIDIA GPU. The web server
can run elsewhere (it only needs HTTP access to the TTS server), but one
box is the simple path.

## 1. TTS server

```sh
cd tts-server
./setup.sh          # venv + deps + ~13 GB model download (one time)
./run_server.sh --host 0.0.0.0 --port 8000
```

`setup.sh` refuses to run until `download_model.py` has a real HuggingFace
repo id in `PONYBOOK_REPO` (released builds ship with it set). The model
downloads from two HF repos: the Ponybook 58-voice checkpoint + voice
patch, and the public base repo for the audio codec/vocoder.

- **Presets** (`preset.conf` or `--preset`): `quality` (~14–16 GB VRAM),
  `balanced` (default, ~9–12 GB), `low_vram` (~7–8 GB), `potato`. Presets
  hot-swap at runtime via the web UI on `http://<server>:8000/`.
- First start loads the model into VRAM (a minute or two);
  `GET /health` reports `model_loaded: true` when ready.
- `pronunciations.txt` — user pronunciation dictionary, hot-reloaded.
  `voice_blend.json` is server-managed state; local changes to it are
  expected.
- First run also fetches a small emotion-classifier model from HuggingFace.

## 2. Ponybook web server

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
./run_web.sh --host 0.0.0.0 --port 8765
```

Open `http://localhost:8765` → settings (gear):

- **TTS server URL** — `http://127.0.0.1:8000` when co-located.
- **LLM base URL / key / model** — any OpenAI-compatible endpoint.
  Examples: `https://api.openai.com/v1` + an API key; a local
  `http://127.0.0.1:11434/v1` (ollama). Use "Test connections".
- Cache cap, prefetch window, idle pre-render toggle, highlight style.

Config lives at `~/.config/bookvoice/config.json`. Notable keys with no
UI: `mic_sink` (virtual mic name for broadcast) and
`idle_block_process_regex` (processes that pause idle pre-rendering —
defaults to TF2's process names; set to `""` to disable the check).

## 3. Run as services (systemd, user units)

```sh
mkdir -p ~/.config/systemd/user
cp packaging/ponybook-tts.service packaging/ponybook-web.service ~/.config/systemd/user/
# edit both files if the repo is not cloned at ~/ponybook
systemctl --user daemon-reload
systemctl --user enable --now ponybook-tts ponybook-web
loginctl enable-linger "$USER"   # keep services running while logged out
```

## 4. Network

- Port **8765** (web app) must be reachable by your phone/other devices;
  allow it through the firewall for your LAN.
- Port **8000** (TTS) only needs to be reachable by the web server.
- **There is no authentication.** Never expose either port to the open
  internet — keep them on your LAN or a private VPN (Tailscale,
  WireGuard).

## 5. The desktop app (optional)

A native GTK3 reader with the same library:
`./run.sh` (needs system PyGObject + GStreamer;
`packaging/ponybook.desktop` is a launcher template).

## Troubleshooting

- **TTS 503 / CUDA OOM** — pick a lighter preset.
- **Playback stalls "TTS server unreachable"** — the app retries and
  recovers by itself once the server is back; check
  `systemctl --user status ponybook-tts`.
- **Annotation never starts** — LLM endpoint unset or wrong; the book
  plays as plain narration until one is configured.
- **Restart hangs** — the web unit ships `TimeoutStopSec=5` + `KillMode=mixed`; if you
  wrote your own unit, copy that (SSE connections block a graceful stop).
