#!/usr/bin/env bash
# One-shot setup for the Ponybook TTS server (Linux + NVIDIA GPU).
#
# Creates a venv, installs deps, and downloads the model (~13 GB total,
# split between the Ponybook HuggingFace repo and the public base repo).
# Run once, then start with:
#     ./run_server.sh --host 0.0.0.0 --port 8000
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

if grep -q '^PONYBOOK_REPO = "CHANGEME' download_model.py; then
  echo "[setup] download_model.py still has the CHANGEME placeholder repo id."
  echo "[setup] Edit PONYBOOK_REPO at the top of download_model.py first."
  exit 1
fi

PY_BIN="${PYTHON:-python3}"
echo "[setup] using $($PY_BIN --version) at $(command -v "$PY_BIN")"

# 1) venv
if [ ! -d venv ]; then
  echo "[setup] creating venv..."
  "$PY_BIN" -m venv venv
fi
PY="$HERE/venv/bin/python"
"$PY" -m pip install --upgrade pip wheel

# 2) torch/torchaudio from the CUDA 12.8 wheel index, then the rest
echo "[setup] installing PyTorch (CUDA 12.8 build)..."
"$PY" -m pip install --index-url https://download.pytorch.org/whl/cu128 \
  "torch==2.11.0" "torchaudio==2.11.0"
echo "[setup] installing server deps..."
"$PY" -m pip install -r requirements.txt

# 3) download the model weights from HuggingFace
echo "[setup] downloading model (~13 GB, one time)..."
"$PY" download_model.py

# 4) sanity-check the runtime bundle
BUNDLE="release/moss_tts_torchopt_runner_bundle"
if [ ! -f "$BUNDLE/portable_tts_runtime.py" ]; then
  echo "[setup] ERROR: bundle runtime not found at $BUNDLE — download failed?"
  exit 1
fi
if [ ! -f "voice_patch/adapter_model.safetensors" ]; then
  echo "[setup] WARNING: voice_patch adapter missing — /blend will be disabled"
fi

echo "[setup] done. Start the server with:  ./run_server.sh --host 0.0.0.0 --port 8000"
echo "[setup] First start loads ~10 GB into VRAM and takes a minute or two."
