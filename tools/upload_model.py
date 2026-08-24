#!/usr/bin/env python
"""Upload the staged Ponybook model to a HuggingFace repo you own.

Usage:
    HF_TOKEN=hf_xxx python tools/upload_model.py <user>/<repo> [staging_dir]

Uploads everything under the staging dir (default
~/ponybook-model-upload): the 45-voice checkpoint, the runtime bundle with
its speaker map, the voice-patch adapter, and the model card. After the
upload, set PONYBOOK_REPO in tts-server/download_model.py to the repo id.
"""
import os
import sys
from pathlib import Path

from huggingface_hub import HfApi


def main():
    if len(sys.argv) < 2 or "/" not in sys.argv[1]:
        sys.exit(__doc__)
    repo_id = sys.argv[1]
    folder = Path(sys.argv[2] if len(sys.argv) > 2
                  else Path.home() / "ponybook-model-upload")
    token = os.environ.get("HF_TOKEN")
    if not token:
        sys.exit("set HF_TOKEN in the environment (never hardcode it)")
    if not (folder / "moss_tts_local_clipper_checkpoint").is_dir():
        sys.exit("no staged checkpoint under %s" % folder)
    api = HfApi(token=token)
    api.create_repo(repo_id, repo_type="model", exist_ok=True)
    print("uploading %s -> %s (several GB; resumable)" % (folder, repo_id))
    api.upload_folder(folder_path=str(folder), repo_id=repo_id,
                      repo_type="model")
    print("done: https://huggingface.co/%s" % repo_id)


if __name__ == "__main__":
    main()
