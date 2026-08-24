"""Map book characters to moss-tts voices, and persist the user's choices."""

import colorsys
import json
import logging
import threading

from .annotate import LLMClient, LLMError, extract_json
from .model import NARRATOR, STRENGTH_MAX, UNKNOWN

log = logging.getLogger("bookvoice.casting")

CAST_PROMPT = """You cast voices for an audiobook. You get book characters (with sample lines) and a roster of available voices with personality notes. Analyze each character's personality, role, age, and speech style from their sample lines, then pick the voice whose persona best matches — ask yourself: which of these voices WOULD this character be?

Rules:
- Every character MUST get a DIFFERENT voice. Never assign the same voice twice, and use only voices from the AVAILABLE list.
- Match personality and archetype first (bookish leader, brash athlete, deadpan cynic, gentle shy one, bombastic villain...), then sex/age when the lines make it clear.
- When a character name matches a voice name, always pick that voice.

Also pick a display color for each character: the hex tint their dialogue is shown in. Use the character's iconic color — coat/mane color for a pony, signature outfit or theme color otherwise — and be creative for original characters. Colors must stay readable as text on a dark background (avoid very dark shades).

Output ONLY JSON: {"casting": {"<character>": "<voice name>", ...}, "colors": {"<character>": "#rrggbb", ...}}
Use each given character name exactly once."""

# Characters that always get the same voice, before any matching.
FIXED_CASTS = {"anon": "anon", "anonymous": "anon", "nonny": "anon"}

# Short persona notes shown to the LLM, keyed by CSV voice name (casefold).
VOICE_PERSONAS = {
    "apple bloom": "energetic young farm filly, earnest kid",
    "applejack": "honest hardworking farm mare, southern drawl, dependable",
    "autumn blaze": "bubbly whimsical chatterbox, loves talking",
    "big mac": "stoic deep-voiced man of few words",
    "cadance": "warm caring princess, gentle and motherly",
    "celestia": "regal wise mentor, serene authority",
    "cheerilee": "friendly patient schoolteacher",
    "chrysalis": "sneering theatrical villainess queen",
    "cozy glow": "sweet-voiced child with a scheming villain streak",
    "diamond tiara": "spoiled rich brat, condescending",
    "discord": "chaotic sardonic trickster, dramatic wit",
    "fluttershy": "very shy soft-spoken gentle soul",
    "goldie delicious": "eccentric elderly storyteller",
    "granny smith": "cranky rambling old granny",
    "luna": "solemn dramatic night princess, formal archaic speech",
    "maud": "deadpan monotone, dry humor, unflappable",
    "mrs. cake": "bustling motherly baker",
    "pinkie": "hyperactive loud party girl, random joy",
    "rainbow": "brash cocky tomboy athlete, competitive",
    "rarity": "dramatic refined fashionista, theatrical elegance",
    "scootaloo": "scrappy tomboy kid",
    "shining armor": "earnest soldier captain, protective big brother",
    "spike": "snarky loyal kid assistant",
    "spitfire": "no-nonsense drill-sergeant flight captain",
    "starlight": "awkward earnest reformed villain, problem-solver",
    "sunburst": "bookish awkward scholar, rambling",
    "sunset shimmer": "confident level-headed reformed bad girl",
    "sweetie belle": "squeaky sweet little kid",
    "thorax": "timid gentle soft-spoken nervous type",
    "tirek": "deep menacing villain warlord",
    "trixie": "boastful stage magician, grandiose third-person",
    "twilight": "earnest bookish perfectionist heroine",
    "zecora": "wise mystical shaman, exotic accent",
    "demo": "boisterous drunken scottish demolitions man",
    "engineer": "laid-back practical texan inventor",
    "heavy": "slow deep russian giant, simple and direct",
    "medic": "manic gleeful german doctor",
    "merasmus": "bombastic theatrical evil wizard",
    "pauling": "overworked deadpan competent assistant",
    "scout": "fast-talking cocky boston brat",
    "sniper": "dry laconic australian professional",
    "soldier": "unhinged shouting patriotic drill-sergeant",
    "spy": "suave sardonic french gentleman",
    "saxton": "over-the-top macho australian adventurer CEO",
    "administrator": "cold commanding older woman, menacing authority",
    "pyro": "muffled mumbling, unintelligible novelty",
    "smolder": "sarcastic tough dragon girl",
    "quibble": "pedantic nerdy superfan, fast nitpicking",
    "silverstream": "excitable naive wide-eyed girl",
    "sandbar": "chill laid-back surfer-dude teen",
    "yona": "loud proud boisterous yak girl",
    "gallus": "sarcastic street-smart teen boy",
    "ember": "blunt no-nonsense tomboy leader",
    "ocellus": "shy studious quiet girl",
    "akyearling": "adventurous no-nonsense author-explorer",
    "gilda": "tough abrasive bully with a soft spot",
    "derpy": "ditzy sweet clumsy mare",
    "anon": "laid-back mellow everyman, deadpan slacker drawl",
}


# Default dialogue tint per voice, keyed like VOICE_PERSONAS: the character's
# coat / signature color. Used when a character casts by name match or fixed
# cast (no LLM color available). Approximate on purpose; user picks override.
VOICE_COLORS = {
    "apple bloom": "#f27092", "applejack": "#fca753",
    "autumn blaze": "#ff9d5c", "big mac": "#d34d43", "cadance": "#f7a8d8",
    "celestia": "#f4b8e0", "cheerilee": "#cc6fb1", "chrysalis": "#78c748",
    "cozy glow": "#f39ac1", "diamond tiara": "#d8a5e0", "discord": "#b5896b",
    "fluttershy": "#f9e26e", "goldie delicious": "#e8c87a",
    "granny smith": "#b8d98a", "luna": "#7a7fd4", "maud": "#a8a0b0",
    "mrs. cake": "#8ed3ef", "pinkie": "#f8a5c2", "rainbow": "#6ec6f0",
    "rarity": "#c8a8e8", "scootaloo": "#f8a45c", "shining armor": "#8fb8f0",
    "spike": "#a8d878", "spitfire": "#f8c84a", "starlight": "#c78fd8",
    "sunburst": "#e8a05a", "sunset shimmer": "#f8b04a",
    "sweetie belle": "#d8b8e8", "thorax": "#88c8a0", "tirek": "#e07858",
    "trixie": "#88b8e8", "twilight": "#c493e8", "zecora": "#c0c8cc",
    "smolder": "#f0a058", "quibble": "#a8c8d8", "silverstream": "#a8d8e8",
    "sandbar": "#a8d8a8", "yona": "#b89078", "gallus": "#88b8d8",
    "ember": "#7ac8e0", "ocellus": "#e8a8c8", "akyearling": "#c8bca0",
    "gilda": "#c8a878", "derpy": "#e8d888",
    "demo": "#a87858", "engineer": "#f0c878", "heavy": "#d8a088",
    "medic": "#a8c8e8", "merasmus": "#a8d8a8", "pauling": "#b8a8d8",
    "scout": "#f0a878", "sniper": "#c8b878", "soldier": "#b87848",
    "spy": "#90a0c8", "saxton": "#e8a858", "administrator": "#c88fa8",
    "pyro": "#e87878",
    "anon": "#a0c090",
}


def valid_color(color) -> str | None:
    """Normalize a #rrggbb string, or None when it is not one."""
    c = str(color or "").strip().lower()
    if len(c) == 7 and c[0] == "#" and all(ch in "0123456789abcdef" for ch in c[1:]):
        return c
    return None


def legible_color(color: str) -> str:
    """Lift too-dark shades so the tint stays readable on the dark theme."""
    r, g, b = (int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    h, li, s = colorsys.rgb_to_hls(r, g, b)
    if li < 0.55:
        r, g, b = colorsys.hls_to_rgb(h, 0.62, s)
    return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))


class CastingStore:
    def __init__(self, path, narrator_voice_id: int, default_voice_id: int):
        self.path = path
        self._lock = threading.RLock()
        self.narrator = {"voice_id": narrator_voice_id, "strength_mult": 1.0}
        self.default_voice_id = default_voice_id
        self.characters: dict[str, dict] = {}
        self._load()

    def _load(self):
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return
        self.narrator.update(data.get("narrator", {}))
        self.default_voice_id = data.get("default_voice_id", self.default_voice_id)
        self.characters = data.get("characters", {})

    def save(self):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "version": 1, "narrator": self.narrator,
                "default_voice_id": self.default_voice_id,
                "characters": self.characters,
            }, indent=2))
            tmp.replace(self.path)

    # ---- queries -------------------------------------------------------------
    def known_names(self) -> list[str]:
        with self._lock:
            return list(self.characters)

    def resolve(self, speaker: str) -> tuple[int, float]:
        """Returns (voice_id, strength_mult) for an annotated speaker name."""
        with self._lock:
            if speaker == NARRATOR:
                return (self.narrator["voice_id"],
                        float(self.narrator.get("strength_mult", 1.0)))
            c = self.characters.get(speaker)
            if c is None:
                low = speaker.casefold()
                for name, entry in self.characters.items():
                    if (name.casefold() == low
                            or low in (a.casefold() for a in entry.get("aliases", []))):
                        c = entry
                        break
            if c is None:
                return self.default_voice_id, 1.0
            return int(c["voice_id"]), float(c.get("strength_mult", 1.0))

    # ---- edits ------------------------------------------------------------------
    def set_voice(self, name: str, voice_id: int, source: str = "user"):
        with self._lock:
            e = self.characters.setdefault(name, {"aliases": [], "strength_mult": 1.0})
            e["voice_id"] = int(voice_id)
            e["source"] = source
        self.save()

    def set_strength(self, name: str, mult: float):
        mult = max(0.0, min(STRENGTH_MAX, mult))
        with self._lock:
            if name == NARRATOR:
                self.narrator["strength_mult"] = mult
            elif name in self.characters:
                self.characters[name]["strength_mult"] = mult
        self.save()

    def set_color(self, name: str, color: str | None):
        """A user-picked text tint (#rrggbb) for the character; None clears."""
        if color is not None:
            color = valid_color(color)
            if color is None:
                raise ValueError("color must be #rrggbb")
        with self._lock:
            entry = (self.narrator if name == NARRATOR
                     else self.characters.get(name))
            if entry is None:
                return
            if color is None:
                entry.pop("color", None)
            else:
                entry["color"] = color
        self.save()

    def backfill_colors(self, speakers: list[dict]) -> bool:
        """Give color-less characters their voice's coat color (old books)."""
        changed = False
        name_by_id = {s["id"]: s["name"].casefold() for s in speakers}
        with self._lock:
            for entry in self.characters.values():
                if entry.get("color"):
                    continue
                c = VOICE_COLORS.get(name_by_id.get(int(entry["voice_id"]), ""))
                if c:
                    entry["color"] = legible_color(c)
                    changed = True
        if changed:
            self.save()
        return changed

    def set_narrator_voice(self, voice_id: int):
        with self._lock:
            self.narrator["voice_id"] = int(voice_id)
        self.save()

    # ---- auto casting --------------------------------------------------------------
    @staticmethod
    def _name_maps(speakers: list[dict]):
        full = {}
        first_words: dict[str, list[int]] = {}
        for s in speakers:
            full[s["name"].casefold()] = s["id"]
            fw = s["name"].casefold().split()[0]
            first_words.setdefault(fw, []).append(s["id"])
        first = {fw: ids[0] for fw, ids in first_words.items()
                 if len(ids) == 1 and fw not in full}
        return full, first

    def match_voice(self, char_name: str, speakers: list[dict]) -> int | None:
        """Exact / unique-first-word / unique-prefix match of a character name."""
        full, first = self._name_maps(speakers)
        low = char_name.casefold()
        if low in full:
            return full[low]
        if low in first:
            return first[low]
        # A voice name that extends the character name ("Apple" -> "apple bloom").
        pref = [vid for name, vid in full.items() if name.startswith(low + " ")]
        if len(pref) == 1:
            return pref[0]
        # A character name that extends the voice name
        # ("Twilight Sparkle" -> voice "Twilight").
        fw = low.split()[0]
        if fw in full:
            return full[fw]
        if fw in first:
            return first[fw]
        # Any word of the character name that names exactly one voice
        # ("Princess Celestia" -> voice "Celestia").
        hits = {full.get(w) or first.get(w)
                for w in low.split() if len(w) >= 4 and (w in full or w in first)}
        if len(hits) == 1:
            return hits.pop()
        return None

    def used_voice_ids(self) -> set[int]:
        with self._lock:
            used = {int(c["voice_id"]) for c in self.characters.values()}
            used.add(int(self.narrator["voice_id"]))
            return used

    def _unused_pool(self, speakers: list[dict]) -> list[int]:
        """Distinct voices nobody has yet, best-trained first."""
        used = self.used_voice_ids()
        avail = [s for s in speakers if s["id"] not in used]
        avail.sort(key=lambda s: -int(s.get("utterances") or 0))
        return [s["id"] for s in avail]

    def auto_cast(self, new_names: list[str], context: dict[str, list[str]],
                  speakers: list[dict], llm: LLMClient | None):
        """Cast characters that have no entry yet. User entries are never
        touched. Every character gets a DIFFERENT voice; only a fixed cast or
        an identity name match may repeat one."""
        with self._lock:
            todo = [n for n in new_names
                    if n not in self.characters and n != NARRATOR and n != UNKNOWN]
        if not todo:
            return
        by_name = {s["name"].casefold(): s["id"] for s in speakers}
        name_by_id = {s["id"]: s["name"].casefold() for s in speakers}

        def coat(vid):
            return VOICE_COLORS.get(name_by_id.get(vid, ""))

        unmatched = []
        for name in todo:
            low = name.casefold()
            fixed = FIXED_CASTS.get(low) or FIXED_CASTS.get(low.split()[0])
            if fixed and fixed in by_name:
                self._put(name, by_name[fixed], "fixed", color=coat(by_name[fixed]))
                continue
            vid = self.match_voice(name, speakers)
            if vid is not None:
                # Identity beats uniqueness; the coat color follows the voice.
                self._put(name, vid, "name_match", color=coat(vid))
            else:
                unmatched.append(name)
        if unmatched and llm is not None:
            try:
                self._llm_cast(unmatched, context, speakers, llm)
            except (LLMError, ValueError) as e:
                log.warning("llm casting failed: %s", e)
        # Leftovers (LLM off or its answer unusable): distinct unused voices.
        with self._lock:
            leftovers = [n for n in todo if n not in self.characters]
        if leftovers:
            pool = self._unused_pool(speakers)
            name_by_id = {s["id"]: s["name"].casefold() for s in speakers}
            for name in leftovers:
                vid = pool.pop(0) if pool else self.default_voice_id
                self._put(name, vid, "auto",
                          color=VOICE_COLORS.get(name_by_id.get(vid, "")))
        self.save()

    def _put(self, name, voice_id, source, color=None):
        with self._lock:
            if name in self.characters and self.characters[name].get("source") == "user":
                return
            old_color = self.characters.get(name, {}).get("color")
            entry = {"voice_id": int(voice_id), "strength_mult": 1.0,
                     "source": source, "aliases": []}
            c = old_color or (legible_color(color) if color else None)
            if c:
                entry["color"] = c
            self.characters[name] = entry

    def _llm_cast(self, names, context, speakers, llm):
        # Only voices nobody uses yet go in the roster, so the LLM cannot
        # produce a duplicate by construction.
        used = self.used_voice_ids()
        avail = [s for s in speakers if s["id"] not in used]
        if not avail:
            return
        by_name = {s["name"].casefold(): s["id"] for s in avail}
        voice_lines = ["- %s: %s" % (s["name"],
                                     VOICE_PERSONAS.get(s["name"].casefold(),
                                                        ""))
                       for s in avail]
        char_lines = []
        for n in names:
            samples = "; ".join(context.get(n, [])[:3])
            char_lines.append("- %s%s" % (n, (" — sample lines: " + samples)
                                          if samples else ""))
        user = ("CHARACTERS:\n%s\n\nAVAILABLE VOICES:\n%s"
                % ("\n".join(char_lines), "\n".join(voice_lines)))
        reply = llm.chat([{"role": "system", "content": CAST_PROMPT},
                          {"role": "user", "content": user}])
        data = extract_json(reply)
        casting = data.get("casting", {})
        colors = data.get("colors", {}) if isinstance(data.get("colors"), dict) else {}
        name_by_id = {s["id"]: s["name"].casefold() for s in avail}
        taken: set[int] = set()
        for char, voice in casting.items():
            vid = by_name.get(str(voice).casefold())
            if char in names and vid is not None and vid not in taken:
                color = (valid_color(colors.get(char))
                         or VOICE_COLORS.get(name_by_id.get(vid, "")))
                self._put(char, vid, "llm", color=color)
                taken.add(vid)
