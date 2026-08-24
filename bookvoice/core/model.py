"""Data structures shared across the application."""

from dataclasses import dataclass, field

SEG_VERSION = 3
PROMPT_VERSION = 3

# Emotion classes served by moss-tts (id 10 "nonverbal" is forbidden and
# id 9 "whispering" is remapped to calm server-side; both stay listed so
# validation can map them).
EMOTION_IDS = {
    "neutral": 0, "happy": 1, "sad": 2, "angry": 3, "annoyed": 4,
    "fearful": 5, "surprised": 6, "calm": 7, "disgusted": 8,
    "whispering": 9, "shouting": 11,
}

EMOTION_ALIASES = {
    "excited": "happy", "joyful": "happy", "cheerful": "happy", "amused": "happy",
    "playful": "happy", "proud": "happy",
    "scared": "fearful", "afraid": "fearful", "terrified": "fearful",
    "nervous": "fearful", "anxious": "fearful", "worried": "fearful",
    "mad": "angry", "furious": "angry", "enraged": "angry",
    "irritated": "annoyed", "frustrated": "annoyed", "exasperated": "annoyed",
    "grumpy": "annoyed", "sarcastic": "annoyed",
    "yelling": "shouting", "screaming": "shouting", "shout": "shouting",
    "whisper": "whispering", "hushed": "whispering", "quiet": "whispering",
    "gentle": "calm", "soft": "calm", "soothing": "calm", "tired": "calm",
    "solemn": "calm", "thoughtful": "calm", "serious": "calm",
    "shocked": "surprised", "astonished": "surprised", "amazed": "surprised",
    "confused": "surprised",
    "depressed": "sad", "mournful": "sad", "crying": "sad", "melancholy": "sad",
    "gloomy": "sad", "somber": "sad",
    "disgust": "disgusted", "revolted": "disgusted",
    "nonverbal": "neutral", "flat": "neutral", "deadpan": "neutral",
}

NARRATOR = "Narrator"
UNKNOWN = "Unknown"

MAX_SEG_CHARS = 280
STRENGTH_MAX = 2.3


def canon_emotion(name: str) -> str:
    """Map any emotion word to one of the valid class names."""
    n = (name or "").strip().lower()
    if n in EMOTION_IDS:
        return n
    return EMOTION_ALIASES.get(n, "neutral")


@dataclass
class Segment:
    i: int            # index within the chapter
    para: int         # paragraph index within the chapter
    start: int        # character offset into the paragraph
    end: int
    kind: str         # "dialogue" | "narration"
    text: str

    def to_json(self) -> dict:
        return {"i": self.i, "para": self.para, "start": self.start,
                "end": self.end, "kind": self.kind, "text": self.text}

    @staticmethod
    def from_json(d: dict) -> "Segment":
        return Segment(d["i"], d["para"], d["start"], d["end"], d["kind"], d["text"])


@dataclass
class Annotation:
    speaker: str = NARRATOR
    emotion: str = "neutral"
    energy: float = 0.3
    strength: float | None = None
    fallback: bool = False

    def to_json(self) -> dict:
        d = {"speaker": self.speaker, "emotion": self.emotion, "energy": self.energy}
        if self.strength is not None:
            d["strength"] = self.strength
        if self.fallback:
            d["fallback"] = True
        return d

    @staticmethod
    def from_json(d: dict) -> "Annotation":
        return Annotation(d.get("speaker", NARRATOR), canon_emotion(d.get("emotion")),
                          float(d.get("energy", 0.3)), d.get("strength"),
                          bool(d.get("fallback")))


@dataclass
class RenderSpec:
    """Everything that determines the audio of one segment."""
    text: str
    speaker_id: int
    emotion_id: int
    energy: float
    strength: float
    temperature: float

    def key_json(self) -> dict:
        return {"text": self.text, "speaker_id": self.speaker_id,
                "emotion_id": self.emotion_id, "energy": round(self.energy, 3),
                "strength": round(self.strength, 3),
                "temperature": round(self.temperature, 3)}


@dataclass
class ChapterDoc:
    """One chapter loaded in memory."""
    idx: int
    title: str
    paragraphs: list[str] = field(default_factory=list)
    segments: list[Segment] = field(default_factory=list)
