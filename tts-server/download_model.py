"""Download the Ponybook TTS model into ./release (run by setup.sh).

The weights are not bundled in this repo — they live on HuggingFace and are
fetched here, from two places:

1. PONYBOOK_REPO — the 45-voice Ponybook checkpoint, the runtime bundle
   (code + speaker map), and the voice-patch adapter.
2. ZDisket/MOSS-TTS-PNY — the unmodified audio codec and vocoder the model
   builds on (already public; no point re-hosting ~7 GB).
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("HF_HUB_ENABLE_HF_TRANSFER", "1")
from huggingface_hub import snapshot_download

# Set to the HuggingFace repo that hosts the Ponybook model.
PONYBOOK_REPO = "ifuckinglovemares/ponybook-tts"
BASE_REPO = "ZDisket/MOSS-TTS-PNY"

HERE = Path(__file__).resolve().parent
RELEASE_DIR = HERE / "release"
RELEASE_DIR.mkdir(parents=True, exist_ok=True)

if "CHANGEME" in PONYBOOK_REPO:
    sys.exit("download_model.py: PONYBOOK_REPO is not set yet — edit the "
             "constant at the top of this file to the published model repo.")

print("[download] Ponybook checkpoint + bundle from", PONYBOOK_REPO)
snapshot_download(
    repo_id=PONYBOOK_REPO, repo_type="model", local_dir=str(RELEASE_DIR),
    allow_patterns=[
        "README.md",
        "moss_tts_local_clipper_checkpoint/**",
        "moss_tts_torchopt_runner_bundle/**",
    ],
)
print("[download] voice patch from", PONYBOOK_REPO)
snapshot_download(
    repo_id=PONYBOOK_REPO, repo_type="model", local_dir=str(HERE),
    allow_patterns=["voice_patch/**"],
)
print("[download] audio codec + vocoder from", BASE_REPO)
snapshot_download(
    repo_id=BASE_REPO, repo_type="model", local_dir=str(RELEASE_DIR),
    allow_patterns=[
        "moss_audio_tokenizer/**",
        "istftnet2_decoder4_50hz/istftnet2_decoder.onnx",
        "istftnet2_decoder4_50hz/export_manifest.json",
    ],
)
print("done — model in", RELEASE_DIR)
