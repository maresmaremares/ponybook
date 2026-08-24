"""LLM annotation: who speaks each line, and with which emotion.

Runs on its own thread. Results are cached per chapter under the book dir,
keyed by content hash + model + prompt version, so each chapter costs one
set of LLM calls ever. Playback never blocks on this: un-annotated segments
simply are not scheduled yet, and a hard LLM failure falls back to plain
narration.
"""

import collections
import hashlib
import json
import logging
import re
import threading

import requests

from .model import (EMOTION_IDS, NARRATOR, PROMPT_VERSION, Annotation,
                    canon_emotion)

log = logging.getLogger("bookvoice.annotate")

CHUNK = 60
CTX = 10

SYSTEM_PROMPT = """You annotate lines of a book for an audiobook. For each numbered line, output who speaks it and the emotional delivery.

Rules:
- A line marked [narration] defaults to speaker "Narrator". Attribution phrases like "said Twilight" are narration.
- The [narration]/[dialogue] tags come from a mechanical quote detector and it misses quotes sometimes. When a line marked [narration] is clearly spoken dialogue — unusual or missing quote marks, dash dialogue, unquoted speech, a quote the detector split wrong — assign the actual speaking character instead of "Narrator". When in doubt, keep "Narrator".
- A line marked [dialogue] is spoken by a character. Name the character. Use the exact canonical name from KNOWN CHARACTERS when the character matches one. Introduce a new name only for a genuinely new character. If the speaker is truly unidentifiable, use "Unknown".
- emotion must be one of: neutral, happy, sad, angry, annoyed, fearful, surprised, calm, disgusted, whispering, shouting.
- energy is a number from 0.0 to 1.0 for intensity. Use 0.3-0.4 as the default. Reserve values above 0.7 for strong moments.
- strength is an optional number from 0.0 to 2.3 for how exaggerated the emotional delivery is. 1.0 is normal. Below 1.0 is flatter and more restrained; above 1.0 is more theatrical. Omit it when normal delivery fits.
- Narration is usually neutral or calm with energy 0.2-0.35.
- Prefer neutral or calm unless the text clearly signals an emotion. Use shouting only for capitalized or exclamation-heavy yelling.
- When a DELIVERY DIRECTION is given, it comes from the listener and OVERRIDES the defaults above: bias every choice (emotion, energy, strength) toward it while keeping obvious story beats (a scream stays a shout).

Output ONLY JSON, no other text:
{"lines":[{"i":<line number>,"speaker":"...","emotion":"...","energy":0.4,"strength":0.9}, ...]}
Output exactly one entry per ANNOTATE line, with the same line numbers. Do not annotate CTX lines."""


class LLMError(Exception):
    pass


class LLMClient:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: int = 120):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self._json_mode_ok = True

    def chat(self, messages: list[dict], temperature: float = 0.1) -> str:
        body = {"model": self.model, "messages": messages, "temperature": temperature}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        for attempt in (1, 2):
            if self._json_mode_ok:
                body["response_format"] = {"type": "json_object"}
            else:
                body.pop("response_format", None)
            try:
                r = requests.post(self.base_url + "/chat/completions",
                                  json=body, headers=headers, timeout=self.timeout)
            except requests.RequestException as e:
                raise LLMError("LLM request failed: %s" % e) from e
            if r.status_code == 400 and self._json_mode_ok and attempt == 1:
                # Some servers reject response_format; drop it once.
                self._json_mode_ok = False
                continue
            if r.status_code != 200:
                raise LLMError("LLM HTTP %s: %s" % (r.status_code, r.text[:300]))
            try:
                return r.json()["choices"][0]["message"]["content"]
            except (ValueError, KeyError, IndexError) as e:
                raise LLMError("bad LLM response shape: %s" % e) from e
        raise LLMError("unreachable")

    def test(self) -> str | None:
        """Returns None on success, or an error message."""
        try:
            self.chat([{"role": "user", "content": "Reply with the JSON {\"ok\":true}"}])
            return None
        except LLMError as e:
            return str(e)


def extract_json(text: str) -> dict:
    """Parse a JSON object from a raw or fenced LLM reply."""
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if m:
        text = m.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in reply")
    return json.loads(text[start:end + 1])


def content_hash(segments) -> str:
    blob = "\x1f".join(s.text for s in segments)
    return hashlib.sha1(blob.encode()).hexdigest()


def _chunk_messages(segments, lo, hi, known_chars, directive=""):
    lines = []
    if directive:
        lines.append("DELIVERY DIRECTION (from the listener): " + directive)
    if known_chars:
        lines.append("KNOWN CHARACTERS: " + ", ".join(sorted(known_chars)))
    if lo > 0:
        lines.append("CTX (context only, do not annotate):")
        for s in segments[max(0, lo - CTX):lo]:
            lines.append("CTX %d [%s] %s" % (s.i, s.kind, s.text))
    lines.append("ANNOTATE:")
    for s in segments[lo:hi]:
        lines.append("%d [%s] %s" % (s.i, s.kind, s.text))
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "\n".join(lines)}]


def _validate(reply: str, segments, lo, hi) -> dict[int, Annotation]:
    data = extract_json(reply)
    raw = data.get("lines")
    if not isinstance(raw, list):
        raise ValueError('reply lacks a "lines" list')
    got: dict[int, Annotation] = {}
    for e in raw:
        if not isinstance(e, dict) or "i" not in e:
            continue
        i = int(e["i"])
        if not (lo <= i < hi):
            continue
        # The LLM may override a [narration] tag with a real speaker: the
        # quote detector misses unusual quoting, and those lines must not
        # get stuck in the narrator's voice.
        speaker = str(e.get("speaker") or NARRATOR).strip() or NARRATOR
        emotion = canon_emotion(str(e.get("emotion", "neutral")))
        try:
            energy = max(0.0, min(1.0, float(e.get("energy", 0.3))))
        except (TypeError, ValueError):
            energy = 0.3
        strength = None
        if e.get("strength") is not None:
            try:
                strength = max(0.0, min(2.3, float(e["strength"])))
            except (TypeError, ValueError):
                strength = None
        got[i] = Annotation(speaker, emotion, energy, strength)
    missing = [i for i in range(lo, hi) if i not in got]
    if missing:
        raise ValueError("missing annotations for lines %s" %
                         ", ".join(map(str, missing[:10])))
    return got


class Annotator:
    """Serial worker that annotates chapters from a job queue.

    The whole book can be queued at once; `priority_key` (set to the chapter
    the user is reading) is always picked first, and a running background
    job yields between chunks when a priority job waits — chapter progress
    persists, so a preempted job resumes where it stopped.
    """

    def __init__(self, llm: LLMClient, get_known_characters,
                 get_directive=lambda: ""):
        self.llm = llm
        self.get_known_characters = get_known_characters
        self.get_directive = get_directive

        # Callbacks (wrapped by the app for thread safety).
        self.on_lines = None       # fn(book_id, chapter_idx, {i: Annotation})
        self.on_progress = None    # fn(book_id, chapter_idx, done, total)
        self.on_done = None        # fn(book_id, chapter_idx, failed: bool)
        self.on_new_characters = None  # fn(names: list[str], context: {name: [lines]})

        self.priority_key: tuple | None = None  # (book_id, chapter_idx)
        self.epoch = 0  # bump after invalidating caches; running jobs restart
        self._dq: collections.deque = collections.deque()
        self._cv = threading.Condition()
        self._current_key: tuple | None = None
        self._quit = False
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="annotator")
        self._thread.start()

    def submit(self, book_id: str, chapter_idx: int, segments, ann_path,
               front: bool = False):
        key = (book_id, chapter_idx)
        job = (key, segments, ann_path)
        with self._cv:
            if key == self._current_key or any(j[0] == key for j in self._dq):
                return
            if front:
                self._dq.appendleft(job)
            else:
                self._dq.append(job)
            self._cv.notify()

    def stop(self):
        with self._cv:
            self._quit = True
            self._cv.notify()

    def _has_queued(self, key) -> bool:
        with self._cv:
            return any(j[0] == key for j in self._dq)

    # ---- persistence --------------------------------------------------------
    @staticmethod
    def load_cached(ann_path, segments, model: str,
                    directive: str = "") -> dict[int, Annotation] | None:
        """Return complete cached annotations, or None."""
        try:
            data = json.loads(ann_path.read_text())
        except (OSError, ValueError):
            return None
        if (data.get("content_hash") != content_hash(segments)
                or data.get("prompt_version") != PROMPT_VERSION
                or data.get("model") != model
                or data.get("directive", "") != (directive or "")
                or not data.get("complete")):
            return None
        lines = data.get("lines", [])
        if len(lines) != len(segments):
            return None
        return {e["i"]: Annotation.from_json(e) for e in lines}

    @classmethod
    def load_partial(cls, ann_path, segments, model: str,
                     directive: str = "") -> dict[int, "Annotation"]:
        """Whatever annotations are on disk so far, complete or not."""
        return {e["i"]: Annotation.from_json(e)
                for e in cls._load_partial(ann_path, segments, model, directive)}

    @staticmethod
    def _load_partial(ann_path, segments, model: str,
                      directive: str = "") -> list[dict]:
        try:
            data = json.loads(ann_path.read_text())
        except (OSError, ValueError):
            return []
        if (data.get("content_hash") != content_hash(segments)
                or data.get("prompt_version") != PROMPT_VERSION
                or data.get("model") != model
                or data.get("directive", "") != (directive or "")):
            return []
        return data.get("lines", [])

    @staticmethod
    def _save(ann_path, segments, model: str, lines: list[dict],
              complete: bool, directive: str = ""):
        ann_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = ann_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "version": 1, "model": model, "prompt_version": PROMPT_VERSION,
            "content_hash": content_hash(segments),
            "directive": directive or "",
            "complete": complete, "lines": lines,
        }))
        tmp.replace(ann_path)

    # ---- worker ---------------------------------------------------------------
    def _loop(self):
        while True:
            with self._cv:
                while not self._dq and not self._quit:
                    self._cv.wait()
                if self._quit:
                    return
                job = None
                if self.priority_key is not None:
                    for j in self._dq:
                        if j[0] == self.priority_key:
                            job = j
                            self._dq.remove(j)
                            break
                if job is None:
                    job = self._dq.popleft()
                self._current_key = job[0]
            requeue = False
            try:
                requeue = not self._run_job(*job)
            except Exception:  # noqa: BLE001
                log.exception("annotator job")
            finally:
                with self._cv:
                    self._current_key = None
                    if requeue and not self._quit:
                        self._dq.append(job)

    def _emit(self, cb, *args):
        if cb:
            try:
                cb(*args)
            except Exception:  # noqa: BLE001
                log.exception("annotator callback")

    def _run_job(self, key, segments, ann_path) -> bool:
        """Returns True when the chapter finished, False when preempted."""
        book_id, chapter_idx = key
        model = self.llm.model
        epoch = self.epoch
        directive = (self.get_directive() or "").strip()
        n = len(segments)
        saved = self._load_partial(ann_path, segments, model, directive)
        lines: list[dict] = list(saved)
        done_map = {e["i"]: Annotation.from_json(e) for e in saved}
        if done_map:
            self._emit(self.on_lines, book_id, chapter_idx, done_map)
        failed = False
        lo = len(lines)
        while lo < n:
            if (self.priority_key not in (None, key)
                    and self._has_queued(self.priority_key)):
                return False  # yield to the chapter the user is reading
            if (self.get_directive() or "").strip() != directive:
                return False  # the delivery direction changed mid-job; restart
            if self.epoch != epoch:
                return False  # caches were invalidated mid-job; restart fresh
            hi = min(n, lo + CHUNK)
            chunk_ann = self._annotate_chunk(segments, lo, hi, directive)
            if chunk_ann is None:
                failed = True
                chunk_ann = {i: Annotation(fallback=True) for i in range(lo, hi)}
            # Report genuinely new character names with sample lines.
            known = set(self.get_known_characters())
            fresh: dict[str, list[str]] = {}
            for i in range(lo, hi):
                sp = chunk_ann[i].speaker
                if sp not in (NARRATOR,) and sp not in known:
                    fresh.setdefault(sp, [])
                    if len(fresh[sp]) < 3:
                        fresh[sp].append(segments[i].text)
            if fresh:
                self._emit(self.on_new_characters, list(fresh), fresh)
            lines.extend(chunk_ann[i].to_json() | {"i": i} for i in range(lo, hi))
            self._save(ann_path, segments, model, lines, complete=hi >= n,
                       directive=directive)
            self._emit(self.on_lines, book_id, chapter_idx, chunk_ann)
            self._emit(self.on_progress, book_id, chapter_idx, hi, n)
            lo = hi
        self._emit(self.on_done, book_id, chapter_idx, failed)
        return True

    def _annotate_chunk(self, segments, lo, hi,
                        directive="") -> dict[int, Annotation] | None:
        messages = _chunk_messages(segments, lo, hi, self.get_known_characters(),
                                   directive)
        last_err = None
        for _ in range(3):
            try:
                reply = self.llm.chat(messages)
            except LLMError as e:
                log.warning("llm: %s", e)
                last_err = str(e)
                continue
            try:
                return _validate(reply, segments, lo, hi)
            except (ValueError, KeyError, TypeError) as e:
                last_err = str(e)
                messages = messages + [
                    {"role": "assistant", "content": reply[:4000]},
                    {"role": "user", "content":
                        "Your reply was invalid: %s. Output ONLY the corrected JSON." % e},
                ]
        log.error("chunk %d-%d fell back to narration: %s", lo, hi, last_err)
        return None
