import re
import unicodedata

from rapidfuzz import fuzz
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.medicine_aliases import (
    DEFAULT_MEDICINE_ALIASES,
    EXACT_ONLY_ALIASES,
    LETTER_NAMES,
    SPOKEN_BRAND_WORDS,
)
from app.database.models import Medicine
from app.repositories.medicine_repository import MedicineRepository
from app.schemas.matching import MedicineMatchCandidate, MedicineMatchResponse


_DEVANAGARI_TO_LATIN = {
    "क्ष": "ksh",
    "त्र": "tr",
    "ज्ञ": "gya",
    "श्र": "shr",
    "अ": "a",
    "आ": "a",
    "इ": "i",
    "ई": "i",
    "उ": "u",
    "ऊ": "u",
    "ऋ": "ri",
    "ए": "e",
    "ऐ": "ai",
    "ओ": "o",
    "औ": "au",
    "ा": "a",
    "ि": "i",
    "ी": "i",
    "ु": "u",
    "ू": "u",
    "ृ": "ri",
    "े": "e",
    "ै": "ai",
    "ो": "o",
    "ऑ": "o",  # "ऑर्थो" is ortho
    "ॉ": "o",  # "डॉक्टर"
    "ौ": "au",
    "ं": "n",
    "ँ": "n",
    "्": "",
    "क": "k",
    "ख": "kh",
    "ग": "g",
    "घ": "gh",
    "ङ": "ng",
    "च": "ch",
    "छ": "chh",
    "ज": "j",
    "झ": "jh",
    "ञ": "ny",
    "ट": "t",
    "ठ": "th",
    "ड": "d",
    "ढ": "dh",
    "ण": "n",
    "त": "t",
    "थ": "th",
    "द": "d",
    "ध": "dh",
    "न": "n",
    "प": "p",
    "फ": "ph",
    "ब": "b",
    "भ": "bh",
    "म": "m",
    "य": "y",
    "र": "r",
    "ल": "l",
    "व": "v",
    "श": "sh",
    "ष": "sh",
    "स": "s",
    "ह": "h",
    "़": "",
}

_PARACETAMOL_TARGETS = ("dolo 650", "crocin", "paracet")
_GENERIC_INGREDIENT_GROUPS = {
    "paracetamol": _PARACETAMOL_TARGETS,
    "acetaminophen": _PARACETAMOL_TARGETS,
    "पैरासिटामोल": _PARACETAMOL_TARGETS,
    "पैरासेटामोल": _PARACETAMOL_TARGETS,
}


def normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    characters = []
    for character in normalized:
        category = unicodedata.category(character)
        if character.isalnum() or category.startswith("M"):
            characters.append(character)
        else:
            characters.append(" ")
    return " ".join("".join(characters).split())


def transliterate_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    output: list[str] = []
    index = 0
    while index < len(normalized):
        character = normalized[index]
        matched = False
        for width in (2, 1):
            part = normalized[index:index + width]
            if part in _DEVANAGARI_TO_LATIN:
                output.append(_DEVANAGARI_TO_LATIN[part])
                index += width
                matched = True
                break
        if matched:
            continue
        if character.isdigit():
            digit = unicodedata.digit(character, None)
            output.append(str(digit) if digit is not None else character)
        elif not unicodedata.category(character).startswith("M"):
            output.append(character)
        index += 1
    return " ".join("".join(output).split())


_PHONETIC_RULES = (
    (re.compile(r"ph"), "f"), (re.compile(r"c(?=[eiy])"), "s"), (re.compile(r"[cqk]+"), "k"),
    (re.compile(r"z"), "j"), (re.compile(r"w"), "v"), (re.compile(r"(?<=[a-z])h"), ""),
    (re.compile(r"[aeiouy]+"), ""), (re.compile(r"([a-z])\1+"), r"\1"),
)


def phonetic_key(value: str) -> str:
    """"सेट्रिज़िन" and "cetirizine" both become "strjn"."""
    key = normalize_text(transliterate_text(value))
    for pattern, replacement in _PHONETIC_RULES:
        key = pattern.sub(replacement, key)
    return key


_HUNDREDS = re.compile(r"(?<!\S)(एक|दो|तीन|चार|पांच|पाँच|छह|सात|आठ|नौ)\s+सौ(?!\S)")
_HUNDRED_VALUES = {"एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "सात": 7, "आठ": 8, "नौ": 9}


def _sound_ratio(a: str, b: str) -> int:
    """Phone-line STT swaps l and n ("एनाफोटल" for ANAFORTAN)."""
    return max(fuzz.ratio(a, b), fuzz.ratio(a.replace("l", "n"), b.replace("l", "n")))


# "डॉक्टर ऑर्थो" for DR. ORTHO: the spoken title is the catalogue's "DR".
_DOCTOR_TITLE = re.compile(r"(?<!\S)(डॉक्टर|डॉ|डाक्टर|डॉक्टर्स|doctor)(?!\S)", re.IGNORECASE)


def _score_text(value: str, targets: set[str]) -> float:
    value = _HUNDREDS.sub(lambda m: str(_HUNDRED_VALUES[m.group(1)] * 100), value)
    value = _DOCTOR_TITLE.sub("dr", value)
    normalized = normalize_text(value)
    transliterated = normalize_text(transliterate_text(value))
    scores = [
        fuzz.ratio(probe, target) / 100.0
        # "साफी" is saphi; SAFI is written with f.
        for probe in (normalized, transliterated, transliterated.replace("ph", "f"))
        for target in targets
        if probe and target
    ]
    words = normalized.split()
    for target in targets:
        if not target:
            continue
        size = len(target.split())
        # "आर्चीटोल स्ट्रिप": the name is compared with the same number of
        # spoken words, so a leftover unit or filler word does not hide it.
        spans = {normalized}
        if not any(ch.isdigit() for ch in normalized) or any(ch.isdigit() for ch in target):
            # A spoken strength is left to the strength rules, unless the
            # catalogue name itself carries it ("CEROM 500").
            spans |= {" ".join(words[i:i + size]) for i in range(len(words) - size + 1)}
        key = phonetic_key(target)
        letters = " ".join(w for w in target.split() if not any(ch.isdigit() for ch in w))
        digits = {w for w in target.split() if w.isdigit()}
        if letters and letters != target and digits and digits <= set(words):
            # "सीरोम 500" for "CEROM 500": the name part sounds the same and the
            # number said is the catalogue name's own number.
            name_key = phonetic_key(letters)
            size = len(letters.split())
            for i in range(len(words) - size + 1):
                sound = phonetic_key(" ".join(words[i:i + size]))
                if len(sound.replace(" ", "")) >= 3:
                    scores.append(0.9 * _sound_ratio(sound, name_key) / 100.0)
                    if len(sound) >= 3 and sound[1:] == name_key[1:]:
                        # "तेरोम 500" / "टेरॉम 500" for CEROM 500: only the first
                        # sound differs and the catalogue name's own number was said.
                        scores.append(0.8)
        for span in spans:
            sound = phonetic_key(span)
            if len(sound.replace(" ", "")) >= 4:
                weight = 0.95 if span == normalized else 0.9
                # "कोम्बी फ्लेम" is COMBIFLAM said in two parts.
                scores.append(weight * max(_sound_ratio(sound, key), _sound_ratio(sound.replace(" ", ""), key.replace(" ", ""))) / 100.0)
    return max(scores, default=0.0)


# Everyday words never part of a sounded-out name ("मुझे चाहिए", "के दो").
_RUN_STOP_WORDS = frozenset((
    "के", "की", "का", "को", "में", "से", "है", "हैं", "और", "मुझे", "चाहिए", "चाहिये", "दो", "दें", "दे", "दीजिए",
    "पत्ते", "पत्ता", "बोतल", "डिब्बे", "डिब्बा", "टैब", "टैबलेट", "सिरप", "वाली", "वाला", "वाले", "जी", "हाँ", "हां",
    "नहीं", "भी", "कर", "ऐड", "एक", "तीन", "चार", "पांच", "पाँच", "ये", "यह", "वो", "भेज", "नाम", "मेरा",
))


def _spelled_letters(word: str) -> str | None:
    """"एपी" is the letters A and P said as one word; None if it is not
    made only of letter names."""
    names = sorted(LETTER_NAMES, key=len, reverse=True)

    def split(rest: str) -> str | None:
        if not rest:
            return ""
        for name in names:
            if rest.startswith(name):
                tail = split(rest[len(name):])
                if tail is not None:
                    return LETTER_NAMES[name] + tail
        return None

    letters = split(word)
    return letters if letters and len(letters) >= 2 else None


def _one_apart(a: str, b: str) -> bool:
    """Sound skeletons that differ by one sound (changed, added or dropped)."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    short, long_ = sorted((a, b), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def brand_key(name: str) -> str:
    """A product name without its strength words: "ATORFIT 10" -> "atorfit",
    "ATORVA-40" -> "atorva", "AMLODAC-AT" -> "amlodac at"."""
    return " ".join(w for w in re.split(r"[\s\-/]+", normalize_text(name)) if w and not any(ch.isdigit() for ch in w))


def _candidate(
    medicine: Medicine, match_type: str
) -> MedicineMatchCandidate:
    return MedicineMatchCandidate(
        medicine_id=medicine.medicine_id,
        medicine_name=medicine.medicine_name,
        description=medicine.description,
        match_type=match_type,
    )


class MedicineMatchingService:
    def __init__(self, db: Session):
        self.db = db
        self.settings = get_settings()
        self.repository = MedicineRepository(db)

    def _aliases(self) -> dict[str, str]:
        aliases = dict(DEFAULT_MEDICINE_ALIASES)
        aliases.update(self.settings.medicine_aliases)
        normalized: dict[str, str] = {}
        for alias, target in aliases.items():
            alias_key = normalize_text(str(alias))
            target_key = normalize_text(str(target))
            if alias_key and target_key:
                normalized[alias_key] = target_key
        return normalized

    def _generic_groups(self) -> dict[str, tuple[str, ...]]:
        groups: dict[str, tuple[str, ...]] = {}
        for name, targets in _GENERIC_INGREDIENT_GROUPS.items():
            normalized_targets = tuple(normalize_text(target) for target in targets)
            for key in (name, transliterate_text(name)):
                normalized_key = normalize_text(key)
                if normalized_key:
                    groups[normalized_key] = normalized_targets
        return groups

    def _candidates_for_names(
        self, medicines: list[Medicine], names: set[str] | tuple[str, ...], match_type: str
    ) -> list[MedicineMatchCandidate]:
        return [
            _candidate(medicine, match_type)
            for medicine in sorted(medicines, key=lambda item: item.medicine_id)
            if normalize_text(medicine.medicine_name) in names
        ]

    _NAME_INTRO = re.compile(r"नाम|\bname\b", re.IGNORECASE)
    _END = r"(?=$|[\s,।.?!])"

    def latinize(self, text: str) -> str:
        """Devanagari brand words and spelled letters, as Sarvam writes Hindi
        speech, in the Latin letters the catalogue uses:
        "एम्लोडेक एटी के 5 पत्ते" -> "amlodac at के 5 पत्ते".
        Only brands of active products are rewritten; letters only right
        after their brand and only when brand + letters is a listed product
        ("एम्लोडेक सी एच" -> "amlodac ch"). A caller's name is never touched."""
        if not text or self._NAME_INTRO.search(text):
            return text
        keys = {brand_key(m.medicine_name) for m in self.repository.list_all_active()}
        keys.discard("")
        words = {w for k in keys for w in k.split()}
        out = text
        for spoken, latin in sorted(SPOKEN_BRAND_WORDS.items(), key=lambda kv: -len(kv[0])):
            if all(w in words for w in latin.split()):
                out = re.sub(rf"(?<!\S){re.escape(spoken)}{self._END}", latin, out)
        # Live call 2026-12-10: Sarvam wrote AMLODAC as "एमलडॉक", a spelling
        # not in the list above. A Devanagari word whose sound skeleton is
        # exactly one listed brand's (एमलडॉक / amlodac: "mldk") is that brand.
        # Exact skeletons of 4+ sounds only, shared by no other brand: "काफी"
        # ("kf") is never SAFI ("sf"); near misses still go to a question.
        skeletons: dict[str, set[str]] = {}
        for word in {k.split()[0] for k in keys}:
            if word.isascii() and word.isalpha():
                skeletons.setdefault(phonetic_key(word), set()).add(word)

        def brand_for(match: re.Match) -> str:
            token = match.group(0)
            skeleton = phonetic_key(transliterate_text(token))
            found = skeletons.get(skeleton, set())
            return next(iter(found)) if len(skeleton) >= 4 and len(found) == 1 else token

        out = re.sub(r"(?<!\S)[\u0900-\u097F]+(?=$|[\s,।.?!])", brand_for, out)
        out = self._brands_in_context(out, keys)
        out = self._join_spoken_runs(out, keys, skeletons)
        out = self._strength_words_after_brand(out, keys)
        # "100 एमएल" / "100 एम एल" / "100 एम.एल." is 100 ml (SAFI 100ML).
        out = re.sub(r"(\d)\s*(?:एम\.?\s*एल\.?|एमएल)(?=$|[\s,।?!])", r"\1 ml", out)
        out = re.sub(r"(\d)\s*(?:एम\.?\s*जी\.?|एमजी)(?=$|[\s,।?!])", r"\1 mg", out)
        spelled: dict[str, list[str]] = {}
        for name, letter in LETTER_NAMES.items():
            spelled.setdefault(letter, []).append(re.escape(name))
        for key in sorted(keys, key=lambda k: -len(k)):
            base, *rest = key.split()
            if not any(len(w) <= 3 and w.isalpha() and w.isascii() for w in rest):
                continue
            parts = []
            for w in rest:
                if len(w) <= 3 and w.isalpha() and w.isascii():
                    parts.append(r"\s*".join(f"(?:{'|'.join(spelled.get(ch, []) + [ch])})" for ch in w))
                else:
                    parts.append(re.escape(w))
            pattern = rf"(?<!\S){re.escape(base)}[\s-]*" + r"[\s-]*".join(parts) + self._END
            out = re.sub(pattern, key, out, flags=re.IGNORECASE)
        return out

    # Strength said as a word right after a brand: "atorva बीस के 5 पत्ते".
    _STRENGTH_WORDS = {
        "पांच": "5", "पाँच": "5", "दस": "10", "बीस": "20", "पच्चीस": "25", "चालीस": "40",
        "पचास": "50", "पचहत्तर": "75", "सौ": "100",
    }

    def _brands_in_context(self, text: str, keys: set[str]) -> str:
        """Live call 2026-12-12 (call 72): "अट्रोवा बीस", "अट्रोवा गोल्ड बीस".
        A Devanagari word with exactly one listed brand's sound skeleton (any
        length, so short brands like ATORVA count) is that brand when the
        words right after it name one of the brand's own products: its
        strength ("10", "बीस"), its letters ("एटी", "सी एच") or its variant
        ("गोल्ड"). A word only one sound off is left as heard: the brand
        question decides it."""
        active = self.repository.list_all_active()
        brand_words = {k.split()[0] for k in keys if k and k.split()[0].isascii() and k.split()[0].isalpha()}
        skeletons: dict[str, set[str]] = {}
        for word in brand_words:
            skeletons.setdefault(phonetic_key(word), set()).add(word)
        numbers: dict[str, set[str]] = {}
        for m in active:
            head = brand_key(m.medicine_name).split()[0] if brand_key(m.medicine_name) else ""
            numbers.setdefault(head, set()).update(
                re.findall(r"\d+(?:\.\d+)?", f"{m.medicine_name} {m.description or ''}"))
        variant_latin = {latin for spoken, latin in SPOKEN_BRAND_WORDS.items() if latin in {"gold", "ultra", "footcare", "liquigel", "max"}}

        def names_product(brand: str, after: str) -> bool:
            if not after:
                return False
            if re.fullmatch(r"\d+(?:\.\d+)?", after) or after in self._STRENGTH_WORDS:
                value = self._STRENGTH_WORDS.get(after, after)
                return value in numbers.get(brand, set())
            latin = SPOKEN_BRAND_WORDS.get(after, after.lower())
            if latin in variant_latin:
                return any(k.startswith(f"{brand} ") and latin in k.split() for k in keys)
            letters = "".join(LETTER_NAMES.get(w) or _spelled_letters(w) or "\0" for w in after.split())
            return "\0" not in letters and f"{brand} {letters}" in keys

        words = text.split(" ")
        for i, word in enumerate(words[:-1]):
            token = word.strip(",।.?!")
            if (word != token or len(token) < 4 or not re.fullmatch(r"[\u0900-\u097F]+", token)
                    or token in _RUN_STOP_WORDS or token in SPOKEN_BRAND_WORDS or token in LETTER_NAMES):
                continue
            skeleton = phonetic_key(token)
            if len(skeleton) < 3:
                continue
            near = {w for sk, ws in skeletons.items() if sk == skeleton for w in ws}
            if len(near) != 1:
                continue
            brand = next(iter(near))
            after = words[i + 1].strip(",।.?!")
            two = " ".join(w.strip(",।.?!") for w in words[i + 1:i + 3]) if not words[i + 1].endswith((",", "।")) else ""
            if names_product(brand, after) or (two and names_product(brand, two)):
                words[i] = brand  # "एम्ब्लोडेक सी एच": two letter words
        return " ".join(words)

    def _strength_words_after_brand(self, text: str, keys: set[str]) -> str:
        """"atorva बीस के 5 पत्ते" / "atorva gold बीस": the number word right
        after the brand (and its variant word) is the strength, written as
        digits. Only before के/की/का, so a count ("atorva बीस पत्ते") is left."""
        heads = {k.split()[0] for k in keys if k}
        words = "|".join(map(re.escape, self._STRENGTH_WORDS))
        variants = "|".join(sorted({k.split()[-1] for k in keys if len(k.split()) > 1}, key=len, reverse=True))
        pattern = re.compile(
            rf"(?<!\S)({'|'.join(map(re.escape, sorted(heads, key=len, reverse=True)))})"
            rf"((?:\s+(?:{variants}))?)\s+({words})(?=\s+(?:के|की|का)(?!\S))", re.IGNORECASE)
        return pattern.sub(lambda m: f"{m.group(1)}{m.group(2)} {self._STRENGTH_WORDS[m.group(3)]}", text)

    def near_brand(self, text: str) -> tuple[str, str] | None:
        """A Devanagari word, said with a count or strength, that is one sound
        away from exactly one listed brand: ("एमलोडॉप", "AMLODAC"). Only for a
        question to the caller; it is never treated as that brand by itself."""
        keys = {brand_key(m.medicine_name) for m in self.repository.list_all_active()}
        names = {k.split()[0]: m.medicine_name.split()[0].split("-")[0]
                 for m in self.repository.list_all_active() for k in [brand_key(m.medicine_name)] if k}
        skeletons: dict[str, set[str]] = {}
        for word in {k.split()[0] for k in keys if k}:
            if word.isascii() and word.isalpha():
                skeletons.setdefault(phonetic_key(word), set()).add(word)
        parts = [p for p in re.split(r"[,।]", text) if re.search(r"\d|पत्ते|पत्ता|बोतल|डब्बे|डिब्बे|स्ट्रिप|टैब|सिरप", p)]
        counts: dict[str, int] = {}
        for part in parts:
            for token in set(re.findall(r"[\u0900-\u097F]+", part)):
                counts[token] = counts.get(token, 0) + 1
        # Only a name repeated over two or more items of a list: one item is
        # already offered by the matcher as a question of its own.
        for part in parts:
            for token in [t for t in re.findall(r"[\u0900-\u097F]+", part) if counts.get(t, 0) >= 2]:
                if len(token) < 5 or token in _RUN_STOP_WORDS or token in SPOKEN_BRAND_WORDS:
                    continue
                skeleton = phonetic_key(transliterate_text(token))
                if len(skeleton) < 4 or skeleton in skeletons:
                    continue
                known = self.search(token)
                if known.status in ("EXACT_MATCH", "STRICT_MATCH") or any(
                        c.match_type != "FUZZY_SUGGESTION" for c in known.candidates):
                    continue  # an alias already names it
                if known.candidates and self.is_clear_winner(token, known.candidates[0]):
                    continue  # "आर्ट्रोफेट": the matcher already takes ATORFIT with a count
                near = {w for s, ws in skeletons.items() if len(s) >= 4 and _one_apart(skeleton, s) for w in ws}
                if len(near) == 1:
                    brand = near.pop()
                    return token, names.get(brand, brand).upper()
        return None

    @staticmethod
    def _join_spoken_runs(text: str, keys: set[str], skeletons: dict[str, set[str]]) -> str:
        """A run of 1-3 Devanagari words read letter by letter / sound by sound.

        Exact only: "ए पी ड्रॉप" (a + p + drop) is APDROP and "अटोरवा"
        (atorva) is ATORVA, both as catalogue brands (live call 2026-12-11:
        APDROP was lost, ATORVA 10 was "not in our list"). A run one sound
        away from exactly one brand ("फोर फ्लैम" ~ CORFLAM) is only written as
        one Latin word, so the matcher can offer it as a question; it is never
        turned into the brand. Number words in it ("फोर") then stay a name.
        """
        brand_words = {k.split()[0].replace("-", "") for k in keys}
        brand_words = {w for w in brand_words if w.isascii() and w.isalpha() and len(w) >= 4}
        words = text.split(" ")
        out: list[str] = []
        i = 0
        while i < len(words):
            done = False
            for n in (3, 2, 1):
                run = words[i:i + n]
                if len(run) < n:
                    continue
                tail = re.search(r"[,।.?!]+$", run[-1])
                core = run[:-1] + [run[-1][:tail.start()] if tail else run[-1]]
                if not all(w and re.fullmatch(r"[ऀ-ॿ]+", w) for w in core):
                    continue
                joined = "".join(LETTER_NAMES.get(w) or _spelled_letters(w) or transliterate_text(w) for w in core)
                joined = re.sub(r"[^a-z]", "", joined.lower())
                replacement = None
                if joined in brand_words:
                    replacement = joined
                elif n >= 2 and not set(core) & _RUN_STOP_WORDS:
                    key = phonetic_key(joined.replace("ph", "f"))
                    near = {w for skel, ws in skeletons.items() if len(skel) >= 5 and _one_apart(key, skel)
                            for w in ws}
                    if len(near) == 1:
                        replacement = joined.replace("ph", "f").replace("ai", "a")
                if replacement:
                    out.append(replacement + (tail.group(0) if tail else ""))
                    i += n
                    done = True
                    break
            if not done:
                out.append(words[i])
                i += 1
        return " ".join(out)

    def brands_in_utterance(self, text: str) -> set[str]:
        """Brand keys of active products said as whole words ("thyronorm")."""
        tokens = f" {normalize_text(text)} "
        keys = {brand_key(m.medicine_name) for m in self.repository.list_all_active()}
        return {k for k in keys if k and f" {k} " in tokens}

    def suggestions_from_utterance(self, text: str) -> list[MedicineMatchCandidate]:
        """Known names inside noisy speech are suggestions, never selections.

        Unknown residual strength/other words must not be discarded to auto-add.
        The caller must explicitly identify the catalogue row on the next turn.
        """
        tokens = normalize_text(text).split()
        medicines = self.repository.list_all_active()
        names = {normalize_text(m.medicine_name) for m in medicines}
        lexicon = {name: name for name in names}
        lexicon.update(self._aliases())
        # "ATORFIT CV 10/75" is said "atorfit CV 10": a combination strength's
        # second number is dropped in speech. Only a short form that names
        # exactly one listed product and is no other product's name is used.
        short: dict[str, set[str]] = {}
        for medicine in medicines:
            if re.search(r"\d\s*/\s*\d", medicine.medicine_name):
                key = normalize_text(re.sub(r"(\d)\s*/\s*\d+(?:\.\d+)?", r"\1", medicine.medicine_name))
                short.setdefault(key, set()).add(normalize_text(medicine.medicine_name))
        for key, full in short.items():
            if len(full) == 1 and key not in names:
                lexicon.setdefault(key, next(iter(full)))
        spans: dict[str, list[tuple[int, int]]] = {}
        for phrase, name in lexicon.items():
            parts = phrase.split()
            for i in range(len(tokens) - len(parts) + 1):
                if tokens[i:i + len(parts)] == parts:
                    spans.setdefault(name, []).append((i, i + len(parts)))
        # "नेबीस्टार 5" names NEBISTAR-5; the NEBISTAR inside it is not a
        # second medicine. A name heard only inside a longer name is dropped.
        mentioned = {
            name for name, own in spans.items()
            if not all(
                any(a <= i and j <= b and (b - a) > (j - i) for other, theirs in spans.items()
                    if other != name for a, b in theirs)
                for i, j in own
            )
        }
        return [_candidate(m, "FUZZY_SUGGESTION") for m in sorted(medicines, key=lambda m: m.medicine_id)
                if normalize_text(m.medicine_name) in mentioned][:self.settings.fuzzy_match_limit]

    def score_candidates(
        self, text: str, limit: int | None = None
    ) -> list[tuple[MedicineMatchCandidate, float]]:
        aliases_by_target: dict[str, set[str]] = {}
        exact_only = {normalize_text(alias) for alias in EXACT_ONLY_ALIASES}
        for alias, target in self._aliases().items():
            if alias not in exact_only:
                aliases_by_target.setdefault(target, set()).add(alias)
        scored: list[tuple[MedicineMatchCandidate, float]] = []
        for medicine in self.repository.list_all_active():
            name_key = normalize_text(medicine.medicine_name)
            targets = {
                name_key,
                normalize_text(transliterate_text(medicine.medicine_name)),
            }
            # "एटोर्वा" for ATORVA-40: the strength is spoken apart and picks
            # the variant later, so the brand alone is a target too.
            brand = brand_key(medicine.medicine_name)
            if brand and brand != name_key:
                targets.add(brand)
            for alias in aliases_by_target.get(name_key, set()):
                targets.add(alias)
                targets.add(normalize_text(transliterate_text(alias)))
            targets.update(self._generic_groups().get(name_key, ()))
            scored.append((
                _candidate(medicine, "FUZZY_SUGGESTION"),
                _score_text(text, targets),
            ))
        scored.sort(
            key=lambda entry: (
                -entry[1],
                entry[0].medicine_name,
                entry[0].medicine_id,
            )
        )
        if limit is None:
            return scored
        return scored[:limit]

    def same_brand(self, candidates: list[MedicineMatchCandidate]) -> list[MedicineMatchCandidate]:
        """Every active product whose name is a candidate's name with another
        strength: ATORFIT 5 -> ATORFIT 5, ATORFIT 10, ATORFIT 20.
        "ATORFIT CV 10/75" is another product (its words differ) and is left out."""
        base = brand_key
        bases = {base(c.medicine_name) for c in candidates}
        bases.discard("")
        return [
            _candidate(m, "FUZZY_SUGGESTION")
            for m in sorted(self.repository.list_all_active(), key=lambda m: m.medicine_id)
            if base(m.medicine_name) in bases
        ]

    def is_clear_winner(self, text: str, candidate: MedicineMatchCandidate) -> bool:
        """The heard name is this product beyond doubt: it scores high and
        every other brand scores clearly lower. Its own strengths do not
        compete (the spoken strength already chose among them)."""
        scored = self.score_candidates(text)
        own = next((s for c, s in scored if c.medicine_id == candidate.medicine_id), 0.0)
        key = brand_key(candidate.medicine_name)
        other = max((s for c, s in scored if brand_key(c.medicine_name) != key), default=0.0)
        return (own >= self.settings.direct_add_min_score
                and own - other >= self.settings.direct_add_min_margin)

    def _best_leading_words(self, text: str) -> list[tuple[MedicineMatchCandidate, float]]:
        """Scores for the whole phrase, or for its leading words when they match
        clearly better: "ए पी ड्रॉप आई ड्रॉप एम एल" is APDROP followed by its form
        and unit, which only pull the name score down. The name comes first;
        the form words still choose the variant afterwards."""
        best = self.score_candidates(text)
        words = text.split()
        for size in range(len(words) - 1, 0, -1):
            if best and best[0][1] >= self.settings.direct_add_min_score:
                break
            if any(ch.isdigit() for ch in " ".join(words[size:])):
                break  # a strength is never dropped ("BRUFEN 400MG" stays whole)
            shorter = self.score_candidates(" ".join(words[:size]))
            if shorter and (not best or shorter[0][1] >= best[0][1] + 0.1):
                best = shorter
        return best

    def search(self, text: str) -> MedicineMatchResponse:
        normalized_text = normalize_text(text)
        medicines = self.repository.list_all_active()
        by_name: dict[str, list[Medicine]] = {}
        for medicine in medicines:
            by_name.setdefault(normalize_text(medicine.medicine_name), []).append(
                medicine
            )

        if not normalized_text:
            return MedicineMatchResponse(
                status="NOT_FOUND",
                requested_text=text,
                candidates=[],
                message="No medicine text was provided.",
            )

        aliases = self._aliases()
        matched_name = normalized_text
        match_type = "EXACT_NAME"
        if normalized_text not in by_name and normalized_text in aliases:
            matched_name = aliases[normalized_text]
            match_type = "ALIAS"

        generic_targets = self._generic_groups().get(normalized_text)
        if generic_targets:
            candidates = self._candidates_for_names(
                medicines, set(generic_targets), "ALIAS"
            )
            if candidates:
                return MedicineMatchResponse(
                    status="CLARIFICATION_REQUIRED",
                    requested_text=text,
                    candidates=candidates,
                    message=(
                        "The generic name matches multiple catalogue brands. "
                        "The customer must select the specific medicine_id."
                    ),
                )

        matched = sorted(
            by_name.get(matched_name, []),
            key=lambda medicine: medicine.medicine_id,
        )
        if matched:
            candidates = [
                _candidate(medicine, match_type) for medicine in matched
            ]
            if len(candidates) == 1:
                return MedicineMatchResponse(
                    status="EXACT_MATCH",
                    requested_text=text,
                    candidates=candidates,
                    message=(
                        "One approved catalogue medicine matched. Add it using "
                        "its medicine_id."
                    ),
                )
            return MedicineMatchResponse(
                status="CLARIFICATION_REQUIRED",
                requested_text=text,
                candidates=candidates,
                message=(
                    "Multiple catalogue variants match. The customer must "
                    "select a specific medicine_id before the item can be added."
                ),
            )

        # "amlodac" alone: every listed AMLODAC is a real choice (10, 5, AT,
        # CH, D, M 50). Offering only the best-scoring two hid the rest.
        family = sorted(
            (m for m in medicines if normalized_text and brand_key(m.medicine_name).split()[:len(normalized_text.split())]
             == normalized_text.split()),
            key=lambda m: m.medicine_id,
        )
        if len({brand_key(m.medicine_name) for m in family}) > 1:
            return MedicineMatchResponse(
                status="CLARIFICATION_REQUIRED",
                requested_text=text,
                candidates=[_candidate(m, "EXACT_NAME") for m in family],
                message="The brand has several listed products. The customer must pick one.",
            )

        scored = self._best_leading_words(text)
        scored = [
            entry for entry in scored
            if entry[1] >= self.settings.fuzzy_match_threshold
        ]
        if scored:
            # "कोम्बी फ्लेम" scores COMBIFLAM 0.95 and CORFLAM 0.74: a clear
            # winner is not buried among weaker look-alikes.
            scored = [entry for entry in scored if entry[1] >= scored[0][1] - 0.1]
        suggestions = [
            candidate
            for candidate, _ in scored[:self.settings.fuzzy_match_limit]
        ]

        message = (
            "No approved catalogue medicine matched exactly. Suggestions, if "
            "shown, are unverified and require the customer to select the "
            "correct catalogue medicine_id."
        )
        return MedicineMatchResponse(
            status="NOT_FOUND",
            requested_text=text,
            candidates=suggestions,
            message=message,
        )
