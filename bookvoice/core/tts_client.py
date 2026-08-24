"""HTTP client for the moss-tts server, with the retry policy from the plan."""

import logging
import time

import requests

log = logging.getLogger("bookvoice.tts")


class PermanentTTSError(Exception):
    """A 400-class failure. Do not retry."""


class TTSUnavailable(Exception):
    """The server stayed unreachable past the retry budget."""


class TTSClient:
    CONNECT_TIMEOUT = 5
    READ_TIMEOUT = 180
    OOM_BACKOFF = (1, 2, 4, 8, 15, 15)
    HEALTH_WAIT_S = 120

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()

    # ---- simple endpoints -------------------------------------------------
    def health(self, timeout: float = 5) -> dict:
        r = self.session.get(self.base_url + "/health", timeout=timeout)
        r.raise_for_status()
        return r.json()

    def speakers(self) -> list[dict]:
        r = self.session.get(self.base_url + "/speakers", timeout=10)
        r.raise_for_status()
        return r.json()

    # ---- synthesis --------------------------------------------------------
    def synth(self, spec, out_path, cancelled=None) -> float:
        """Render one segment to a wav file. Returns the duration in seconds.

        `spec` is a RenderSpec. `cancelled` is an optional callable; when it
        returns True, retries stop early with TTSUnavailable.
        """
        body = {
            "text": spec.text,
            "speaker_id": spec.speaker_id,
            "style_emotion_id": spec.emotion_id,
            "style_energy": spec.energy,
            "style_strength": spec.strength,
            "audio_temperature": spec.temperature,
            "format": "wav",
        }
        oom_tries = 0
        while True:
            if cancelled and cancelled():
                raise TTSUnavailable("cancelled")
            try:
                r = self.session.post(self.base_url + "/tts", json=body,
                                      timeout=(self.CONNECT_TIMEOUT, self.READ_TIMEOUT))
            except requests.RequestException as e:
                log.warning("tts connection error: %s", e)
                self._wait_healthy(cancelled)
                continue
            if r.status_code == 200:
                tmp = out_path.with_suffix(".part")
                tmp.write_bytes(r.content)
                tmp.replace(out_path)
                try:
                    return float(r.headers.get("X-Duration-Sec", "0"))
                except ValueError:
                    return 0.0
            if r.status_code == 400:
                raise PermanentTTSError(r.text[:200])
            if r.status_code == 503:
                if oom_tries >= len(self.OOM_BACKOFF):
                    raise TTSUnavailable("GPU OOM persisted: " + r.text[:200])
                time.sleep(self.OOM_BACKOFF[oom_tries])
                oom_tries += 1
                continue
            # 500 (model mid-reload) and anything else: wait for health.
            log.warning("tts %s: %s", r.status_code, r.text[:200])
            self._wait_healthy(cancelled)

    def _wait_healthy(self, cancelled=None):
        deadline = time.monotonic() + self.HEALTH_WAIT_S
        while time.monotonic() < deadline:
            if cancelled and cancelled():
                raise TTSUnavailable("cancelled")
            try:
                h = self.health(timeout=3)
                if h.get("model_loaded") and not h.get("reloading"):
                    return
            except requests.RequestException:
                pass
            time.sleep(2)
        raise TTSUnavailable("server did not become healthy in %ss" % self.HEALTH_WAIT_S)
