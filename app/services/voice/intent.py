import json
import logging
import re
import unicodedata

import httpx
from pydantic import BaseModel, Field, ValidationError

from app.core.config import Settings
from app.core.enums import OrderUnit, VoiceIntent
from app.services.matching_service import normalize_text
from app.services.voice.types import ParsedIntent, VoicePendingState

logger = logging.getLogger(__name__)

HINDI_HINTS = {
    "mujhe",
    "mujhko",
    "chahiye",
    "chahiyo",
    "karo",
    "kardo",
    "kijiye",
    "patte",
    "patta",
    "goli",
    "goliyan",
    "dawa",
    "dawai",
    "batao",
    "kitni",
    "kitna",
    "haan",
    "nahi",
    "theek",
    "thik",
    "bhijwao",
    "bhijwa",
    "band",
    "khatam",
    "hatao",
    "badal",
    "wala",
    "wali",
    "kya",
    "hai",
    "hain",
    "dena",
    "dedo",
    "aakhri",
    "akhri",
    "pehla",
    "pehli",
    "doosra",
    "doosri",
    "teesra",
}

UNAMBIGUOUS_HINDI_HINTS = {
    "mujhe",
    "mujhko",
    "chahiye",
    "chahiyo",
    "karo",
    "kardo",
    "kijiye",
    "patte",
    "patta",
    "goli",
    "dawa",
    "dawai",
    "batao",
    "kitni",
    "kitna",
    "haan",
    "nahi",
    "theek",
    "thik",
    "bhijwao",
    "bhijwa",
    "hatao",
    "badal",
    "aakhri",
    "akhri",
    "pehla",
    "pehli",
    "doosra",
    "doosri",
    "teesra",
}

# Whisper spells "चाहिए" in English letters many ways on phone audio:
# chahiye, chahie, chaiye, chiyaye, chaahiye, chahiyee.
# Also "CHAHIYAY", "chahiya", "cahye" (live calls and phone clips); five
# letters or more so "chai" or "che" (six) are not taken.
_CHAHIYE = re.compile(r"^(?=\w{5,}$)ch?(?:a{1,2}h?i{0,2}|i)y?(?:a?y)?(?:e{1,2}|ay|ai|a|ye|aye)$")

# English words that show the caller really switched to English. A Hindi
# session switches on one request word ("add clomin", "help") or two small
# words, so a medicine name, "yes", or Whisper noise such as "Thank you" or
# "THAT IS CLIP" keeps a Hindi call in Hindi. Units and numbers are left out:
# Hindi-mode Whisper writes पत्ते as "STRIPS" and numbers as digits.
ENGLISH_REQUEST_WORDS = {
    "add", "need", "want", "please", "give", "remove", "delete", "change",
    "update", "help", "show",
}
# Phone phrases a Hindi caller says in English; they never change the language.
_ENGLISH_CALL_PHRASES = {
    "please", "repeat", "again", "sorry", "hello", "hi", "pardon", "what", "say", "can", "you",
    "come", "ok", "okay", "yes", "no", "one", "more", "time", "once", "speak", "slowly", "sir",
}
ENGLISH_SMALL_WORDS = {
    "i", "me", "my", "the", "of", "to", "is", "it", "can", "would", "like",
    "make", "quantity", "last", "item", "what", "how",
}


def fold_latin(token: str) -> str:
    """Drop accents from an English-letter token (CHAHIÉ -> chahie)."""
    if any("ऀ" <= character <= "ॿ" for character in token):
        return token
    decomposed = unicodedata.normalize("NFKD", token)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _is_hindi_filler(token: str) -> bool:
    return token in FILLER_WORDS or bool(_CHAHIYE.match(token))


GREETING_WORDS = {
    "hi",
    "hello",
    "hey",
    "namaste",
    "namaskar",
    "नमस्ते",
    "नमस्कार",
    "हैलो",
    "हेलो",
}

CONFIRM_PHRASES = (
    "confirm",
    "please confirm",
    "place order",
    "place the order",
    "book order",
    "book the order",
    "order confirm",
    "confirm order",
    "order kar do",
    "order kardo",
    "confirm kar do",
    "confirm kardo",
    "yes",
    "yes please",
    "ok",
    "okay",
    "haan",
    "han",
    "ha",
    "theek hai",
    "thik hai",
    "हाँ",
    "हां",
    "कन्फर्म",
    "कन्फर्म करो",
    "ऑर्डर कन्फर्म",
    "ऑर्डर कर दो",
    "ठीक है",
    "हो गया",
    # Live-call spellings: "order confirmed.", "2 STOPS KANFUM".
    "confirmed",
    "order confirmed",
    "conform",
    "kanfarm",
    "kanfirm",
    "kanfum",
    # "ऑर्डर कर दो" as Whisper writes it ("ORAT KARDO").
    "orat kardo",
    "orat kar do",
    "ordar kardo",
    "ordar kar do",
    "haan ji",
    "ji haan",
    "कंफर्म",
    "कनफर्म",
    "कंफर्म करो",
    "कन्फर्म कीजिए",
    "कंफर्म कीजिए",
    "जी हाँ",
    "हाँ जी",
)

CANCEL_PHRASES = (
    "cancel",
    "cancel order",
    "cancel the order",
    "order cancel",
    "cancel kar do",
    "cancel kardo",
    "cancel kar",
    "mat bhejo",
    "नहीं भेजो",
    "कैंसिल",
    "कैंसिल करो",
    # Sarvam spellings of "cancel".
    "कैंसल",
    "केंसल",
    "कैन्सल",
    "रद्द",
    "रद्द करो",
)

SUMMARY_PHRASES = (
    "summary",
    "order summary",
    "show summary",
    "show the summary",
    "review order",
    "review my order",
    "order review",
    "order batao",
    "order dikhao",
    "kya order",
    "kya hai order",
    "list batao",
    "सारांश",
    "सारांश दो",
    "ऑर्डर बताओ",
    "ऑर्डर दिखाओ",
    "ऑर्डर बताइए",
    "ऑर्डर दिखाइए",
    "ऑर्डर सारांश",
    # "repeat": the caller asks to hear the order again.
    "फिर से बताइए",
    "फिर से बताओ",
    "दोबारा बताइए",
    "दोबारा बताओ",
    "क्या क्या लिखा",
    "repeat order",
    "repeat karo",
    "phir se batao",
)

END_PHRASES = (
    "bye",
    "goodbye",
    "good bye",
    "end call",
    "call end",
    "end the call",
    "hang up",
    "phone rakho",
    "phone rakh do",
    "call band",
    "band karo",
    "अलविदा",
    "फोन रखो",
    "फोन रख दो",
    "कॉल बंद",
    "कॉल खत्म",
)

HELP_PHRASES = (
    "help",
    "madad",
    "मदद",
    "what can you do",
    "how does this work",
    "how to use",
    "kya kar sakte",
    "क्या कर सकते",
    "कैसे करें",
)

REMOVE_PHRASES = (
    "remove",
    "delete",
    "remove item",
    "delete item",
    "remove last",
    "delete last",
    "hatao",
    "hata do",
    "hata",
    "nikaal",
    "nikalo",
    "nikaal do",
    "हटाओ",
    "हटा दो",
    "निकालो",
    "निकाल दो",
)

UPDATE_PHRASES = (
    "update",
    "update item",
    "change",
    "change quantity",
    "change item",
    "modify",
    "badal",
    "badal do",
    "बदल",
    "बदल दो",
    "quantity change",
    "make it",
)

QUANTITY_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "a": 1,
    "an": 1,
    "ek": 1,
    "do": 2,
    "doe": 2,
    "dho": 2,
    "doh": 2,
    "dou": 2,
    "teen": 3,
    "char": 4,
    "chaar": 4,
    "panch": 5,
    "paanch": 5,
    "chhah": 6,
    "cheh": 6,
    "saat": 7,
    "aath": 8,
    "nau": 9,
    "das": 10,
    "gyarah": 11,
    "barah": 12,
    "pandrah": 15,
    "bees": 20,
    "एक": 1,
    "दो": 2,
    "तीन": 3,
    "चार": 4,
    "पांच": 5,
    "पाँच": 5,
    "छह": 6,
    "छः": 6,
    "सात": 7,
    "आठ": 8,
    "नौ": 9,
    "दस": 10,
    "ग्यारह": 11,
    "बारह": 12,
    "पंद्रह": 15,
    "बीस": 20,
}

UNIT_ALIASES: dict[OrderUnit, tuple[str, ...]] = {
    OrderUnit.STRIP: (
        # Live call 2026-12-09: "5 स्टेप चाहिए" for "5 स्ट्रिप".
        "स्टेप",
        "strips",
        "strip",
        "pattas",
        "patta",
        "patte",
        "pattey",
        "pate",
        "patey",
        "pathe",
        "fatte",
        "phatte",
        # "2 PAKTA" for "दो पत्ते" (live call 2026-11-20 20:54 IST).
        "pakta",
        "pakte",
        # Whisper's spellings of स्ट्रिप on phone audio ("DOSCRIP", "dos trip").
        "scrip",
        "scrips",
        "stip",
        "stips",
        "strep",
        "streps",
        "stripe",
        "stripes",
        "trip",
        "trips",
        "steps",
        "istrip",
        "istrips",
        "shrip",
        "shrips",
        # "DOESRIPT" for "दो स्ट्रिप" (live call 2026-11-20 21:17 IST).
        "sript",
        "sripts",
        "srip",
        "srips",
        "script",
        "scripts",
        "इस्ट्रिप",
        "स्त्रिप",
        "स्ट्रिप्स",
        "स्ट्रिप",
        "स्ट्रीप्स",
        "स्ट्रीप",
        "पत्ते",
        "पत्ता",
        "पत्तों",
        "पत्ती",
        "पट्टी",
        "पट्टे",
        "पते",
        "पटे",
    ),
    OrderUnit.TABLET: (
        "tablets",
        "tablet",
        "tabs",
        "tab",
        "golis",
        "goli",
        "गोलियां",
        "गोली",
        "टैबलेट",
        "टैबलेट्स",
    ),
    OrderUnit.BOTTLE: (
        "bottles",
        "bottle",
        "botal",
        "बोतल",
        "बोतलें",
        # "एक बॉटल" as Sarvam writes it.
        "बॉटल",
        "बॉटल्स",
        "बोटल",
        "सिरप",
        "syrup",
    ),
    OrderUnit.BOX: (
        "boxes",
        "box",
        "dabba",
        "dabbe",
        "डिब्बा",
        "डिब्बे",
        # Live call 2026-12-09: "एपी ड्रॉप 5 डब्बे" (how callers say it).
        "डब्बा",
        "डब्बे",
        "डब्बों",
        "बॉक्स",
    ),
    # Live call 2026-12-10: "सेरेटॉप क्रीम की एक ट्यूब" (a cream is a tube).
    OrderUnit.UNIT: ("units", "unit", "यूनिट", "पीस", "piece", "pieces", "नग",
                     "tube", "tubes", "ट्यूब", "ट्यूबें"),
}

UNIT_ALIAS_LOOKUP = {
    alias.casefold(): unit
    for unit, aliases in UNIT_ALIASES.items()
    for alias in aliases
}

_QUANTITY_PATTERN = "|".join(
    re.escape(value)
    for value in sorted(QUANTITY_WORDS, key=len, reverse=True)
)
_UNIT_PATTERN = "|".join(
    re.escape(value)
    for value in sorted(UNIT_ALIAS_LOOKUP, key=len, reverse=True)
)
_QUANTITY_BEFORE_UNIT = re.compile(
    rf"(?<!\w)(?P<qty>\d+|{_QUANTITY_PATTERN})\s*"
    rf"(?:x\s*)?(?P<unit>{_UNIT_PATTERN})(?!\w)",
    re.IGNORECASE,
)
_QUANTITY_AFTER_UNIT = re.compile(
    rf"(?<!\w)(?P<unit>{_UNIT_PATTERN})\s*"
    rf"(?:x\s*)?(?P<qty>\d+|{_QUANTITY_PATTERN})(?!\w)",
    re.IGNORECASE,
)
_UNIT_ONLY = re.compile(
    rf"(?<!\w)(?P<unit>{_UNIT_PATTERN})(?!\w)",
    re.IGNORECASE,
)
_QUANTITY_KEYWORD = re.compile(
    rf"(?:quantity|qty|मात्रा|संख्या|kitni|kitna)[^\d]{{0,20}}"
    rf"(?P<qty>\d+|{_QUANTITY_PATTERN})",
    re.IGNORECASE,
)
_QUANTITY_ACTION = re.compile(
    rf"(?<!\w)(?P<qty>\d+|{_QUANTITY_PATTERN})\s*"
    rf"(?:kar do|kardo|कर दो|kijiye|कीजिए)(?!\w)",
    re.IGNORECASE,
)
_STANDALONE_NUMBER = re.compile(r"(?<![\w-])\d{1,4}(?![\w-])")
_STRENGTH_WITH_UNIT = re.compile(
    r"(?<!\d)\d{1,4}(?:\s*(?:mg|mcg|ml|gm|g|iu|%))(?!\w)",
    re.IGNORECASE,
)
# Pack size read back from a catalogue option, e.g. "15S" or "15'S".
_PACK_SIZE = re.compile(r"(?<!\w)\d{1,3}\s*'?\s*s(?!\w)", re.IGNORECASE)
_DIGITS = re.compile(r"\d+")

FILLER_WORDS = {
    "i",
    "want",
    "need",
    "add",
    "please",
    "some",
    "of",
    "the",
    "a",
    "an",
    "for",
    "me",
    "my",
    "medicine",
    "medicines",
    "med",
    "dawa",
    "dawai",
    "davai",
    "चाहिए",
    "चाहिये",
    "चाहीए",
    "चाइए",
    "चालिए",
    "muje",
    "mujhey",
    "मुझे",
    "मुझको",
    "को",
    "कृपया",
    "जोड़ो",
    "जोड़िए",
    "जोड़",
    "ऐड",
    "एड",
    "add",
    "कर",
    "करो",
    "डालो",
    "डालिए",
    "karo",
    "kar",
    "kardo",
    "dena",
    "dedo",
    "de",
    "dijiye",
    "लाओ",
    "लाइए",
    "chahiye",
    "mujhe",
    "mujhko",
    "ka",
    "ki",
    "ke",
    "se",
    "mein",
    "and",
    "aur",
    "का",
    "की",
    "के",
    "से",
    "में",
    "और",
    "also",
    "bhi",
    "भी",
    "जरूरत",
    "जरुरत",
    "है",
    "हैं",
    "hai",
    "hain",
    "want",
    "give",
    "lao",
    "do",
}

ORDINAL_WORDS = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "1st": 1,
    "2nd": 2,
    "3rd": 3,
    "4th": 4,
    "5th": 5,
    "pehla": 1,
    "pehli": 1,
    "pahla": 1,
    "pahli": 1,
    "doosra": 2,
    "doosri": 2,
    "dusra": 2,
    "dusri": 2,
    "teesra": 3,
    "teesri": 3,
    # Whisper spellings on phone audio.
    "pela": 1,
    # "PAHEL DALO" for "पहला डालो" (live call 2026-11-20 21:27 IST).
    "pahel": 1,
    "pehel": 1,
    "pehela": 1,
    "pahala": 1,
    "pahela": 1,
    "pehle": 1,
    "pahle": 1,
    "doosara": 2,
    "dusara": 2,
    "doosre": 2,
    "dusre": 2,
    "tisra": 3,
    "tisri": 3,
    "tesra": 3,
    "teesara": 3,
    "teesre": 3,
    "tisre": 3,
    "पहला": 1,
    "पहले": 1,
    "दुसरा": 2,
    "दूसरे": 2,
    "तीसरे": 3,
    "पहली": 1,
    "दूसरा": 2,
    "दूसरी": 2,
    "तीसरा": 3,
    "तीसरी": 3,
    "चौथा": 4,
    "पांचवां": 5,
    # Feminine/oblique forms ("चौथी वाली", "छठी वाली") and Hinglish.
    "चौथी": 4,
    "चौथे": 4,
    "पांचवी": 5,
    "पाँचवीं": 5,
    "पांचवीं": 5,
    "पाँचवां": 5,
    "पाँचवी": 5,
    "पांचवे": 5,
    "छठी": 6,
    "छठा": 6,
    "छठे": 6,
    "chautha": 4,
    "chauthi": 4,
    "panchvi": 5,
    "panchva": 5,
    "sixth": 6,
    "6th": 6,
}

CONTROL_INTENTS = {
    VoiceIntent.CONFIRM_ORDER,
    VoiceIntent.CANCEL_ORDER,
    VoiceIntent.SHOW_SUMMARY,
    VoiceIntent.END_CALL,
    VoiceIntent.HELP,
}


def detect_language(text: str, default: str = "hi") -> str:
    if any("\u0900" <= character <= "\u097f" for character in text):
        return "hi"
    normalized = normalize_text(text)
    tokens = {fold_latin(token) for token in normalized.split()}
    if tokens & UNAMBIGUOUS_HINDI_HINTS:
        return "hi"
    if any(_CHAHIYE.match(token) for token in tokens):
        return "hi"
    if len(tokens & HINDI_HINTS) >= 2:
        return "hi"
    if not any(character.isalpha() for character in text):
        return default
    if default == "hi":
        # Live call 2026-12-10: a Hindi caller's "Please repeat." turned the
        # rest of the call to English. A Hindi call stays Hindi unless the
        # caller asks for English or speaks a whole English sentence.
        if "english" in tokens:
            return "en"
        if tokens <= _ENGLISH_CALL_PHRASES:
            return "hi"
        if tokens & ENGLISH_REQUEST_WORDS or len(tokens & ENGLISH_SMALL_WORDS) >= 2:
            return "en"
        return "hi"
    return "en"


def _contains_phrase(normalized_text: str, phrase: str) -> bool:
    normalized_phrase = normalize_text(phrase)
    if not normalized_phrase:
        return False
    text_tokens = normalized_text.split()
    phrase_tokens = normalized_phrase.split()
    length = len(phrase_tokens)
    return any(
        text_tokens[index : index + length] == phrase_tokens
        for index in range(len(text_tokens) - length + 1)
    )


def _contains_any(normalized_text: str, phrases: tuple[str, ...]) -> bool:
    return any(
        _contains_phrase(normalized_text, phrase) for phrase in phrases
    )


def _parse_quantity_value(value: str) -> int | None:
    normalized = normalize_text(value)
    if not normalized:
        return None
    if normalized.isdigit():
        quantity = int(normalized)
        return quantity if quantity > 0 else None
    quantity = QUANTITY_WORDS.get(normalized.casefold())
    return quantity if quantity and quantity > 0 else None


def _unit_for_alias(value: str) -> OrderUnit | None:
    return UNIT_ALIAS_LOOKUP.get(value.casefold())


_STRIP_WORD = r"(?:strips?|scrips?|stips?|streps?|stripes?|trips?|istrips?|shrips?|sripts?|srips?|scripts?)"
# "DOESTRIP", "DOSCRIP", "teenstrip": number and unit heard as one word.
# Hindi strip words in English letters, as Whisper writes them.
_HINDI_STRIP_WORD = r"(?:patte|patta|pate|patey|pattey|pathe|fatte|phatte|pakta|pakte)"
# "KDOPATTE" for "के दो पत्ते": a glued के/की is dropped as well.
_MERGED_QUANTITY_UNIT = re.compile(
    rf"(?<!\w)(?:ke|ki|k)?(ek|do|doe|dho|doh|teen|char|chaar|panch|paanch|\d{{1,3}})"
    rf"(?=(?:{_STRIP_WORD}|{_HINDI_STRIP_WORD})(?!\w))",
    re.IGNORECASE,
)
# "those strips", "egg strip": Whisper hears दो / एक as English words.
_NUMBER_AS_ENGLISH = re.compile(
    rf"(?<!\w)(those|though|dose|doze|dough|dos|egg|ake|aek)\s+(?={_STRIP_WORD}(?!\w))",
    re.IGNORECASE,
)
_NUMBER_AS_ENGLISH_VALUE = {"egg": "ek", "ake": "ek", "aek": "ek"}
# "2-strip": a hyphen between a number and a word.
_NUMBER_HYPHEN = re.compile(r"(?<=\d)-(?=[^\W\d_])")
# दो on its own, as an answer to "how many?".
DO_AS_ENGLISH_WORDS = {"those", "though", "dough", "doe", "dho", "doh"}


# "DO A STRIP" for "दो स्ट्रिप": the "a" is not a second count (it made 1).
_NUMBER_THEN_A = re.compile(
    rf"(?<!\w)(ek|do|doe|teen|char|chaar|panch|paanch|\d{{1,3}})\s+(?:a|an)\s+"
    rf"(?=(?:{_STRIP_WORD}|{_HINDI_STRIP_WORD})(?!\w))",
    re.IGNORECASE,
)


# "5 डिब्बे दे दो", "पांच कर दो", "ऐड कर दो": this दो is the verb "give / do",
# not the number 2. Only at the end of a phrase.
_DO_AS_VERB = re.compile(
    r"(?<!\w)(दे|कर|करके|जोड़|जोड|डाल|भेज|de|kar)\s+(?:दो|do)(?=\s*(?:[।,.!?]|$))",
    re.IGNORECASE,
)


def without_do_verb(text: str) -> str:
    """Used only for the answer to a count question (live call 2026-12-11
    18:45: "5 बोतल ऐड कर दो", "पांच कर दो"). In a new request the दो is left
    alone: a misheard name with an unclear count is still asked as a yes/no."""
    def phrase(part: str) -> str:
        words = normalize_text(part).split()
        if any(w in _NOT_A_COUNT_PHRASE for w in words):
            return part  # "ऑर्डर कन्फर्म कर दो" stays a confirmation
        if not any(w.isdigit() or w in QUANTITY_WORDS for w in words if w not in {"दो", "do"}):
            return part
        return _DO_AS_VERB.sub(lambda match: match.group(1), part)

    return "".join(phrase(p) for p in re.split(r"(?<=[।,.!?])", text))


_NOT_A_COUNT_PHRASE = frozenset({
    "ऑर्डर", "आर्डर", "order", "कन्फर्म", "confirm", "कैंसल", "cancel", "हटा", "remove", "बंद",
})


def normalize_spoken_quantities(text: str) -> str:
    text = _NUMBER_HYPHEN.sub(" ", text)
    text = _NUMBER_THEN_A.sub(lambda match: match.group(1) + " ", text)
    text = _MERGED_QUANTITY_UNIT.sub(lambda match: match.group(1) + " ", text)
    return _NUMBER_AS_ENGLISH.sub(
        lambda match: _NUMBER_AS_ENGLISH_VALUE.get(match.group(1).lower(), "do") + " ", text
    )


_AMBIGUOUS_QUANTITY_CONNECTOR = r"(?:or|ya|या|और|to|[-–—])"
_AMBIGUOUS_QUANTITY_RANGE = re.compile(
    rf"(?<!\w)(?P<first>\d{{1,3}}|{_QUANTITY_PATTERN})\s*"
    rf"{_AMBIGUOUS_QUANTITY_CONNECTOR}\s*"
    rf"(?P<second>\d{{1,3}}|{_QUANTITY_PATTERN})(?!\w)",
    re.IGNORECASE,
)


def quantity_values(text: str) -> list[int]:
    cleaned = normalize_spoken_strengths(normalize_spoken_quantities(text))
    cleaned = re.sub(r"(?<!\w)MED-\d+(?!\w)", " ", cleaned, flags=re.IGNORECASE)
    for regex in (_STRENGTH_WITH_UNIT, _PACK_SIZE):
        cleaned = regex.sub(" ", cleaned)
    values: list[int] = []
    for token in normalize_text(cleaned).split():
        if token in {"a", "an"}:
            continue
        value = _parse_quantity_value(token)
        if value is None:
            # "CHARIS TIP" for "चार स्ट्रिप": a Hindi number word with sounds
            # stuck to it. Only words of 3+ letters, so "do" is not guessed.
            value = next(
                (number for word, number in _HINDI_NUMBER_PREFIXES if token.startswith(word)),
                None,
            )
        if value is not None and value not in values:
            values.append(value)
    return values


def has_ambiguous_quantity(text: str) -> bool:
    cleaned = normalize_spoken_quantities(text)
    range_match = _AMBIGUOUS_QUANTITY_RANGE.search(cleaned)
    if range_match is not None:
        first = _parse_quantity_value(range_match.group("first"))
        second = _parse_quantity_value(range_match.group("second"))
        if first is not None and second is not None and first != second:
            return True

    befores = list(_QUANTITY_BEFORE_UNIT.finditer(cleaned))
    # "ड्यूफालेक सिरप 150 ml की दो बोतल" (Saaras v4): "सिरप 150" is no count
    # when a strength unit follows the number.
    afters = [found for found in _QUANTITY_AFTER_UNIT.finditer(cleaned)
              if not _STRENGTH_UNIT_AFTER.match(cleaned, found.end())]
    # "डोलो 650 पत्ते दो": 650 is the strength, not a second count.
    strengths = {
        id(before) for before in befores
        if any(_strength_then_unit_count(before, after) for after in afters)
    }
    values = {
        value
        for found in befores + afters
        if id(found) not in strengths
        if (value := _parse_quantity_value(found.group("qty"))) is not None
    }
    return len(values) > 1


def has_ambiguous_quantity_answer(text: str) -> bool:
    return len(quantity_values(text)) > 1


def first_quantity_word(text: str) -> int | None:
    """Return the only quantity candidate in a bare quantity answer.

    Multiple candidates ("4-8", "five or six") are uncertain, so no number is
    returned and the caller hears a repeat prompt instead.
    """
    values = quantity_values(text)
    return values[0] if len(values) == 1 else None


_HINDI_NUMBER_PREFIXES = sorted(
    (
        (word, number) for word, number in QUANTITY_WORDS.items()
        if word.isascii() and len(word) >= 3 and word not in {"one", "two", "six", "ten", "an"}
        and word in {"teen", "char", "chaar", "panch", "paanch", "saat", "aath", "das", "barah", "bees"}
    ),
    key=lambda pair: -len(pair[0]),
)


_NAME_SUFFIX_UNITS = {"tab", "tabs"}


def _unit_is_part_of_name(text: str, match) -> bool:
    """"CLOMIN TAB" is a medicine name, not the unit tablet: a short unit word
    right after another word (not a number) belongs to that name."""
    if match.group("unit").casefold() not in _NAME_SUFFIX_UNITS:
        return False
    if "qty" in match.groupdict() and match.start("qty") < match.start("unit"):
        return False  # "2 tab": number first, so it is the unit.
    before = re.search(r"([^\W\d_]+)\W*$", text[: match.start("unit")])
    return bool(before) and before.group(1).casefold() not in QUANTITY_WORDS


def _first_unit_match(regex, text):
    for match in regex.finditer(text):
        if _unit_is_part_of_name(text, match):
            continue
        if regex is _QUANTITY_AFTER_UNIT and _STRENGTH_UNIT_AFTER.match(text, match.end()):
            continue  # "सिरप 150 ml": the strength, not a count of 150
        return match
    return None


# "क्रेमाफिन प्लस की तीन": a count word after के/की with no unit word. Number
# words only: "मॉन्टेयर के 10" is the 10MG strength, not ten packs.
_QUANTITY_AFTER_KE = re.compile(
    rf"(?<!\S)(?:के|की|ke|ki)\s+(?P<qty>{_QUANTITY_PATTERN})(?!\S)"
    # "डोलो की चार की जगह सात": the old count of a correction, not the new one.
    rf"(?!\s+(?:की|के|का)?\s*(?:जगह|बजाय|jagah|jagha)(?!\S))",
    re.IGNORECASE,
)


# "ड्यूफालक 150ml की 3" / "डोलो 650 के 2" (Saaras v4 writes digits): a small
# number after के/की right behind the strength is the count. Without a
# strength before it ("मॉन्टेयर के 10") the number stays the strength.
_DIGIT_COUNT_AFTER_STRENGTH = re.compile(
    r"(?<![\d.])\d{2,4}(?:\.\d+)?\s*(?:mg|ml|mcg|एमजी|एमएल)?\s+(?:के|की|का|ke|ki|ka)\s+"
    r"(?P<qty>[1-9]\d?)(?![\d.])(?!\s*(?:mg|ml|mcg|एमजी|एमएल|जगह|बजाय|jagah)(?![^\W\d_]))",
    re.IGNORECASE,
)


# Live call: "DR ORTHO OIL 60ML 5 add karo": the size, then the count, then the verb.
_COUNT_AFTER_VOLUME = re.compile(
    r"(?<![\d.])\d{2,4}\s*(?:ml|एमएल|एम\s*एल)\s+(?P<qty>[1-9]\d?)\s+(?:ऐड|एड|add|जोड़|जोड|डाल)",
    re.IGNORECASE,
)


_STRENGTH_UNIT_AFTER = re.compile(
    r"\s*(?:mg|ml|mcg|gm|g|एमजी|एम\s*जी|एमएल|एम\s*एल|मिलीग्राम|मिलीलीटर|ग्राम)(?![^\W\d_])", re.IGNORECASE)


def _strength_then_unit_count(before, after) -> bool:
    """"डोलो 650 पत्ते दो" (recording 2026-12-07): the number before the unit
    is the strength and the count follows the unit. Never 650 strips.

    Only a number above 100 (no valid count) is taken as the strength:
    "5 स्ट्रिप दो" is "give 5 strips", since दो also means "give"."""
    if before is None or after is None or before.start("unit") != after.start("unit"):
        return False
    first = before.group("qty")
    return first.isdigit() and int(first) > 100


def extract_quantity_unit(
    text: str,
) -> tuple[int | None, OrderUnit | None, str]:
    text = normalize_spoken_quantities(text)
    before = _first_unit_match(_QUANTITY_BEFORE_UNIT, text)
    after = _first_unit_match(_QUANTITY_AFTER_UNIT, text)
    candidates = [match for match in (before, after) if match is not None]
    if candidates:
        match = min(candidates, key=lambda item: item.start())
        if len(candidates) == 2 and candidates[1].start() < candidates[0].start() < candidates[1].end():
            match = candidates[0]  # "टैबलेट 5 स्ट्रिप": the unit after the number counts
        if _strength_then_unit_count(before, after):
            match = after
            quantity = _parse_quantity_value(match.group("qty"))
            unit = _unit_for_alias(match.group("unit"))
            # The strength stays in the text for matching ("डोलो 650").
            remaining = text[: match.start()] + " " + text[match.end() :]
            return quantity, unit, remaining
        quantity = _parse_quantity_value(match.group("qty"))
        unit = _unit_for_alias(match.group("unit"))
        remaining = text[: match.start()] + " " + text[match.end() :]
        return quantity, unit, remaining

    match = _first_unit_match(_UNIT_ONLY, text)
    counted = _QUANTITY_AFTER_KE.search(text)
    if counted is None or _parse_quantity_value(counted.group("qty")) is None:
        counted = _DIGIT_COUNT_AFTER_STRENGTH.search(text)
    if counted is None or _parse_quantity_value(counted.group("qty")) is None:
        counted = _COUNT_AFTER_VOLUME.search(text)
    if counted is not None and _parse_quantity_value(counted.group("qty")) is not None:
        quantity = _parse_quantity_value(counted.group("qty"))
        remaining = text[: counted.start("qty")] + " " + text[counted.end("qty") :]
        if match is None:
            return quantity, None, remaining
        unit = _unit_for_alias(match.group("unit"))
        unit_match = _first_unit_match(_UNIT_ONLY, remaining)
        if unit_match is not None:
            remaining = remaining[: unit_match.start()] + " " + remaining[unit_match.end() :]
        return quantity, unit, remaining
    if match is None:
        return None, None, text
    unit = _unit_for_alias(match.group("unit"))
    remaining = text[: match.start()] + " " + text[match.end() :]
    return None, unit, remaining


def extract_quantity(text: str) -> int | None:
    quantity, _, _ = extract_quantity_unit(text)
    if quantity is not None:
        return quantity
    for regex in (_QUANTITY_KEYWORD, _QUANTITY_ACTION):
        match = regex.search(text)
        if match is not None:
            quantity = _parse_quantity_value(match.group("qty"))
            if quantity is not None:
                return quantity
    normalized = normalize_text(text)
    return _parse_quantity_value(normalized)


def normalize_spoken_strengths(text: str) -> str:
    # Exact linguistic forms only, never guess an unclear spoken strength.
    # ASR may insert a comma between a strength number and its spoken unit.
    text = re.sub(r"[,،।]", " ", text)
    # Latin forms include phone-audio mishearings of "MG" right after a number
    # ("200, NJ"). Only the digits pick a variant, and the caller still hears
    # the order summary and must confirm it.
    units = (
        r"(?:एम\s*जी|मिली\s*ग्राम|मिलीग्राम|mg|mgs|milli\s*grams?|"
        r"m\s*g|em\s*ji|em\s*jee|nj|mj)"
    )
    hundreds = {
        200: ("दो सौ", "टू हंड्रेड", "टू हन्ड्रेड", "two hundred"),
        400: ("चार सौ", "फोर हंड्रेड", "four hundred"),
        600: ("छह सौ", "छः सौ", "सिक्स हंड्रेड", "six hundred"),
    }
    for value, forms in hundreds.items():
        alternatives = "|".join(re.escape(form) for form in forms)
        text = re.sub(rf"(?<!\w)(?:{alternatives})\s*{units}(?!\w)", f"{value}mg", text, flags=re.IGNORECASE)
    text = re.sub(rf"(?<!\w)(\d+)\s*{units}(?!\w)", lambda match: f"{int(match.group(1))}mg", text, flags=re.IGNORECASE)
    return text


def clean_medicine_query(text: str) -> str:
    remaining = normalize_spoken_strengths(text)
    for regex in (_STRENGTH_WITH_UNIT, _PACK_SIZE, _STANDALONE_NUMBER):
        remaining = regex.sub(" ", remaining)
    normalized = normalize_text(remaining)
    tokens = [
        folded
        for folded in (fold_latin(token) for token in normalized.split())
        if not _is_hindi_filler(folded)
    ]
    return " ".join(tokens)


def extract_ordinal(text: str) -> int | None:
    normalized = normalize_text(text)
    if normalized.isdigit():
        value = int(normalized)
        return value if value > 0 else None
    tokens = normalized.split()
    for token in tokens:
        ordinal = ORDINAL_WORDS.get(token)
        if ordinal is not None:
            return ordinal
    match = re.search(
        r"(?:option|number|candidate|item|विकल्प|नंबर)\s+(\d+)",
        normalized,
    )
    if match is not None:
        value = int(match.group(1))
        return value if value > 0 else None
    return None


def extract_strength_tokens(text: str) -> set[str]:
    without_id = re.sub(r"(?<!\w)MED-\d+(?!\w)", " ", text, flags=re.IGNORECASE)
    remaining = normalize_spoken_strengths(extract_quantity_unit(without_id)[2])
    remaining = _PACK_SIZE.sub(" ", remaining)
    # "12.5" is one strength (THYRONORM 12.5), never 12 and 5.
    return {_strength_value(value) for value in re.findall(r"\d+(?:\.\d+)?", remaining)}


def _strength_value(value: str) -> str:
    number = float(value)
    return str(int(number)) if number.is_integer() else f"{number:g}"


def description_strength_tokens(description: str) -> set[str]:
    return set(_DIGITS.findall(description))


def contains_medicine_id(text: str) -> str | None:
    match = re.search(r"\bMED-\d+\b", text, re.IGNORECASE)
    return match.group(0).upper() if match is not None else None


def mentions_last_item(text: str) -> bool:
    normalized = normalize_text(text)
    tokens = set(normalized.split())
    return bool(
        tokens
        & {
            "last",
            "latest",
            "akhri",
            "aakhri",
            "आखिरी",
            "अंतिम",
        }
    )


# A bare yes is not a go-ahead when the same sentence asks for something:
# "हाँ कैंसल कर दो", "हाँ डोलो हटा दो", "हाँ पैंटोसिड के चार पत्ते भी जोड़ दो"
# right after the read-back confirmed the order.
_WEAK_CONFIRM_PHRASES = (
    "yes", "yes please", "ok", "okay", "haan", "han", "ha", "theek hai", "thik hai",
    "हाँ", "हां", "ठीक है", "हो गया", "haan ji", "ji haan", "जी हाँ", "हाँ जी",
)
# Words that ask to add even next to an explicit "confirm": the read-back
# follows the add, so nothing the caller asked for is dropped by confirming.
# ("चाहिए" is not one: "X नहीं चाहिए, बाकी ऑर्डर रखो" keeps the order.)
_STRONG_ADD_MARKERS = ("जोड़", "जोड", "जोड़ो", "ऐड", "add", "भी")


def is_weak_confirm_only(normalized_text: str) -> bool:
    strong = [phrase for phrase in CONFIRM_PHRASES if phrase not in _WEAK_CONFIRM_PHRASES]
    return _contains_any(normalized_text, _WEAK_CONFIRM_PHRASES) and not _contains_any(normalized_text, tuple(strong))


def _detect_intent(normalized_text: str, has_item_signal: bool, real_item: bool = False) -> VoiceIntent:
    if _contains_any(normalized_text, CANCEL_PHRASES):
        return VoiceIntent.CANCEL_ORDER
    if _contains_any(normalized_text, END_PHRASES):
        return VoiceIntent.END_CALL
    if _contains_any(normalized_text, SUMMARY_PHRASES):
        return VoiceIntent.SHOW_SUMMARY
    if _contains_any(normalized_text, CONFIRM_PHRASES) and not (
        has_item_signal and _contains_any(normalized_text, _STRONG_ADD_MARKERS)
    ) and not (
        is_weak_confirm_only(normalized_text)
        and (
            _contains_any(normalized_text, REMOVE_PHRASES)
            or _contains_any(normalized_text, UPDATE_PHRASES)
            or (has_item_signal and _contains_any(normalized_text, _STRONG_ADD_MARKERS))
        )
    ) and not (
        # "हाँ डोलो 650 के 2 पत्ते": a yes word next to a count or a name is
        # dictation, never the go-ahead for the order.
        real_item and is_weak_confirm_only(normalized_text)
    ):
        return VoiceIntent.CONFIRM_ORDER
    if _contains_any(normalized_text, HELP_PHRASES):
        return VoiceIntent.HELP
    if _contains_any(normalized_text, REMOVE_PHRASES):
        return VoiceIntent.REMOVE_ITEM
    if _contains_any(normalized_text, UPDATE_PHRASES):
        return VoiceIntent.UPDATE_ITEM
    tokens = normalized_text.split()
    if tokens and set(tokens).issubset(GREETING_WORDS):
        return VoiceIntent.HELP
    if extract_ordinal(normalized_text) is not None:
        return VoiceIntent.SELECT_CANDIDATE
    if has_item_signal:
        return VoiceIntent.ADD_ITEM
    return VoiceIntent.UNKNOWN


class DeterministicIntentParser:
    def parse(
        self,
        text: str,
        *,
        language: str,
        pending: VoicePendingState | None = None,
    ) -> ParsedIntent:
        detected_language = detect_language(text, default=language)
        normalized = normalize_text(text)
        quantity, unit, remaining = extract_quantity_unit(text)
        medicine_query = clean_medicine_query(remaining)
        medicine_id = contains_medicine_id(text)
        has_item_signal = bool(medicine_query or medicine_id or quantity or unit)
        name_words = [t for t in (medicine_query or "").split() if t not in _CONFIRM_TALK]
        real_item = bool(quantity or medicine_id or name_words)
        intent = _detect_intent(normalized, has_item_signal, real_item)

        if intent in {VoiceIntent.UPDATE_ITEM, VoiceIntent.REMOVE_ITEM}:
            item_reference = text
        else:
            item_reference = None

        return ParsedIntent(
            intent=intent,
            language=detected_language,
            medicine_query=medicine_query or None,
            medicine_id=medicine_id,
            quantity=quantity,
            unit=unit,
            item_reference=item_reference,
            source="deterministic",
        )


class LLMIntentOutput(BaseModel):
    intent: str = "unknown"
    medicine_name: str | None = None
    quantity: int | None = Field(default=None, gt=0)
    unit: str | None = None
    item_reference: str | None = None
    candidate_reference: str | None = None


class OllamaIntentParser:
    def __init__(self, settings: Settings):
        self.settings = settings

    def parse(
        self,
        text: str,
        *,
        language: str,
        pending: VoicePendingState | None = None,
    ) -> ParsedIntent:
        pending_text = (
            pending.model_dump_json() if pending is not None else "none"
        )
        system_prompt = (
            "Extract medicine-order intent from the customer's Hindi, English, "
            "or Hinglish utterance. Return one JSON object only with keys: "
            "intent, medicine_name, quantity, unit, item_reference, "
            "candidate_reference. Allowed intents are add_item, update_item, "
            "remove_item, help, unknown. Never invent medicine ids or "
            "medicines. Unit must be one of TABLET, STRIP, BOTTLE, BOX, UNIT. "
            "Do not confirm, cancel, summarize, or end a call. Current pending "
            f"state: {pending_text}"
        )
        payload = {
            "model": self.settings.ollama_model,
            "stream": False,
            "format": "json",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": text},
            ],
            "options": {"temperature": 0, "num_predict": 200},
        }
        url = self.settings.ollama_base_url.rstrip("/") + "/api/chat"
        with httpx.Client(
            timeout=self.settings.ollama_timeout_seconds
        ) as client:
            response = client.post(url, json=payload)
            response.raise_for_status()
        content = response.json().get("message", {}).get("content", "")
        if isinstance(content, str):
            content = content.strip().strip("`")
            if content.startswith("json"):
                content = content[4:].lstrip()
        try:
            output = LLMIntentOutput.model_validate(json.loads(content))
        except (json.JSONDecodeError, ValidationError, TypeError) as exc:
            raise ValueError("Invalid JSON returned by Ollama.") from exc

        try:
            intent = VoiceIntent(output.intent)
        except ValueError:
            intent = VoiceIntent.UNKNOWN
        try:
            unit = OrderUnit(output.unit) if output.unit else None
        except ValueError:
            unit = None

        return ParsedIntent(
            intent=intent,
            language=detect_language(text, default=language),
            medicine_query=output.medicine_name,
            quantity=output.quantity,
            unit=unit,
            item_reference=output.item_reference,
            candidate_reference=output.candidate_reference,
            source="ollama",
        )


class HybridIntentParser:
    def __init__(
        self,
        deterministic: DeterministicIntentParser,
        llm: OllamaIntentParser,
    ):
        self.deterministic = deterministic
        self.llm = llm

    def parse(
        self,
        text: str,
        *,
        language: str,
        pending: VoicePendingState | None = None,
    ) -> ParsedIntent:
        deterministic = self.deterministic.parse(
            text, language=language, pending=pending
        )
        if deterministic.intent in CONTROL_INTENTS:
            return deterministic
        if deterministic.intent in {
            VoiceIntent.ADD_ITEM,
            VoiceIntent.UPDATE_ITEM,
            VoiceIntent.REMOVE_ITEM,
            VoiceIntent.SELECT_CANDIDATE,
        }:
            return deterministic
        try:
            llm_result = self.llm.parse(
                text, language=language, pending=pending
            )
        except Exception as exc:
            logger.warning("Ollama intent extraction failed: %s", exc)
            return deterministic
        if llm_result.intent in CONTROL_INTENTS:
            return deterministic
        if (
            llm_result.intent == VoiceIntent.UNKNOWN
            and not llm_result.medicine_query
        ):
            return deterministic
        deterministic.medicine_query = (
            llm_result.medicine_query or deterministic.medicine_query
        )
        deterministic.quantity = (
            llm_result.quantity or deterministic.quantity
        )
        deterministic.unit = llm_result.unit or deterministic.unit
        deterministic.item_reference = (
            llm_result.item_reference or deterministic.item_reference
        )
        deterministic.candidate_reference = (
            llm_result.candidate_reference or deterministic.candidate_reference
        )
        deterministic.intent = llm_result.intent
        deterministic.source = "ollama"
        return deterministic


def build_intent_parser(settings: Settings) -> DeterministicIntentParser:
    deterministic = DeterministicIntentParser()
    if not settings.voice_llm_enabled:
        return deterministic
    return HybridIntentParser(
        deterministic,
        OllamaIntentParser(settings),
    )


# Spoken hundreds for strengths: "दो सौ", "char sau", Whisper's "car so",
# "six fifty" (650), "तीन सौ पच्चीस" (325). Used where a strength is expected,
# e.g. the answer to "BRUFEN 200MG चाहिए, 400MG या 600MG?".
_HUNDREDS_DIGITS = {
    "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "छः": 6,
    "सात": 7, "आठ": 8, "नौ": 9,
    "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "car": 4, "paanch": 5,
    "panch": 5, "chhe": 6, "chhah": 6, "che": 6, "saat": 7, "aath": 8, "nau": 9,
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9,
}
_HUNDRED_WORDS = {"सौ", "sau", "so", "sow", "saw", "hundred", "हंड्रेड", "हन्ड्रेड"}
_TENS_WORDS = {
    "पचास": 50, "pachas": 50, "pachaas": 50, "fifty": 50,
    "पच्चीस": 25, "pachchis": 25, "pachis": 25,
    "बीस": 20, "bees": 20, "twenty": 20,
}


def split_spoken_hundreds(text: str) -> tuple[set[str], str]:
    """Strength values said in words, and the text without those words."""
    tokens = normalize_text(text).split()
    values: set[str] = set()
    keep: list[str] = []
    index = 0
    while index < len(tokens):
        digit = _HUNDREDS_DIGITS.get(tokens[index])
        if digit is not None and index + 1 < len(tokens):
            nxt = tokens[index + 1]
            if nxt in _HUNDRED_WORDS:
                value, used = digit * 100, 2
                if index + 2 < len(tokens) and tokens[index + 2] in _TENS_WORDS:
                    value += _TENS_WORDS[tokens[index + 2]]
                    used = 3
                values.add(str(value))
                index += used
                continue
            if nxt in _TENS_WORDS:  # "six fifty", "three twenty five" style
                tens = _TENS_WORDS[nxt]
                used = 2
                if nxt in {"twenty", "बीस", "bees"} and index + 2 < len(tokens) and tokens[index + 2] in {"five", "पांच", "पाँच", "paanch"}:
                    tens, used = 25, 3
                values.add(str(digit * 100 + tens))
                index += used
                continue
        keep.append(tokens[index])
        index += 1
    return values, " ".join(keep)


def spoken_hundreds(text: str) -> set[str]:
    return split_spoken_hundreds(text)[0]


# "नहीं" while the agent is choosing a variant or asking a quantity means
# "not this one", not a correction of the order.
NEGATIVE_WORDS = {
    "नहीं", "नही", "nahi", "nahin", "nai", "nhi", "no", "nope", "नो", "galat",
    "गलत", "wrong", "mat", "मत", "ना",
}
_NEGATIVE_FILLERS = {
    "ji", "जी", "bhai", "भाई", "sir", "सर", "yeh", "ye", "यह", "ये", "wo", "woh",
    "वो", "वह", "please", "chahiye", "चाहिए", "चाहिये", "nahi", "ye", "दवा", "dawa",
}


def is_plain_negative(text: str) -> bool:
    tokens = [fold_latin(token) for token in normalize_text(text).split()]
    if not tokens or not any(token in NEGATIVE_WORDS for token in tokens):
        return False
    return all(token in NEGATIVE_WORDS or token in _NEGATIVE_FILLERS for token in tokens)



# "छोड़ दो" / "skip" / "अभी नहीं" / "बाद में" to a question about one medicine:
# that medicine is left out; the rest of the order and the list go on.
_SKIP_PHRASES = [normalize_text(p) for p in (
    "छोड़ दो", "छोड़ दीजिए", "छोड़ दिजिए", "छोड़ दें", "छोड़ दे", "छोड़ो", "छोड़िए", "छोड़",
    "रहने दो", "रहने दीजिए", "रहने दें", "अभी नहीं", "अभी नहीं चाहिए", "बाद में", "बाद में बताता हूँ",
    "chhod do", "chod do", "chhodo", "rehne do", "rahne do", "abhi nahi", "baad mein", "baad me",
    "skip", "skip it", "skip this", "cancel this", "cancel it", "later", "not now",
)]
_SKIP_PATTERN = re.compile(
    r"(?<!\S)(?:" + "|".join(re.escape(p) for p in sorted(set(_SKIP_PHRASES), key=len, reverse=True)) + r")(?!\S)"
)
_SKIP_FILLERS = {"इसे", "इसको", "यह", "ये", "वो", "उसे", "दवा", "वाली", "वाला", "जी", "ठीक", "है", "ok",
                 "okay", "this", "one", "please", "अभी", "abhi", "कर", "kar", "मैं", "हूँ", "बताता", "बताती"}


def mentions_skip(text: str) -> bool:
    """A skip phrase anywhere in the sentence ("..., उसे छोड़ दो, बाकी ऑर्डर रखो")."""
    return bool(_SKIP_PATTERN.search(normalize_text(text)))


def is_skip_request(text: str) -> bool:
    normalized = normalize_text(text)
    if not _SKIP_PATTERN.search(normalized):
        return False
    rest = [fold_latin(t) for t in _SKIP_PATTERN.sub(" ", normalized).split()]
    return all(t in NEGATIVE_WORDS or t in _NEGATIVE_FILLERS or t in _SKIP_FILLERS for t in rest)

# "नहीं" / "बस, इतना ही" / "that's all" to "और कोई दवा चाहिए?": the caller is done.
_DONE_MARKERS = {
    "bas", "बस", "itna", "itnahi", "इतना", "nothing", "done", "enough", "all",
    "kuch", "kuchh", "कुछ", "पूरा", "pura", "hogaya", "होगया",
}
_DONE_FILLERS = _NEGATIVE_FILLERS | {
    "hi", "ही", "aur", "और", "else", "that", "thats", "that's", "s", "is", "it",
    "more", "hai", "है", "ho", "हो", "gaya", "गया", "gya", "baaki", "बाकी", "bus",
    "itni", "इतनी", "abhi", "अभी", "nhi", "नहीं", "nahi", "no", "thanks", "thank",
    "you", "dhanyavad", "धन्यवाद", "शुक्रिया", "ok", "okay", "ठीक", "theek", "thik",
}


def is_nothing_more(text: str) -> bool:
    if is_plain_negative(text):
        return True
    tokens = [fold_latin(token) for token in normalize_text(text).split()]
    if not tokens or len(tokens) > 7:
        return False
    if not any(token in _DONE_MARKERS or token in NEGATIVE_WORDS for token in tokens):
        return False
    return all(
        token in _DONE_MARKERS or token in NEGATIVE_WORDS or token in _DONE_FILLERS
        for token in tokens
    )


# "मेरा नाम महेश्वरी है" / "my name is Ravi" / "जी, रमेश बोल रहा हूँ" -> the name.
_NAME_FILLERS = {
    "मेरा", "मेरी", "नाम", "है", "हैं", "mera", "meri", "naam", "nam", "hai", "my",
    "name", "is", "i", "am", "im", "this", "मैं", "main", "mai", "बोल", "रहा", "रही",
    "हूँ", "हूं", "हु", "bol", "raha", "rahi", "hoon", "hun", "hu", "जी", "ji", "sir",
    "सर", "madam", "मैडम", "नमस्ते", "namaste", "namaskar", "नमस्कार", "hello", "हेलो",
    "हैलो", "hallo", "hi", "हाय", "हाँ", "हां", "haan", "han", "से", "se", "यह", "ये",
    "speaking", "here", "its", "it", "s", "the", "जी।", "बोल रहा", "ok", "okay", "ओके",
    # "मुझे मेरा नाम नितिन प्रजापति है" (live call 2026-11-22).
    "मुझे", "mujhe", "मेरे", "mere", "हमारा", "hamara", "हम", "hum", "जी,", "का", "ka",
}
_NOT_A_NAME = {
    "नहीं", "नही", "nahi", "no", "yes", "दवा", "dawa", "dawai", "दवाई", "medicine",
    "order", "ऑर्डर", "आर्डर", "confirm", "कन्फर्म", "cancel", "कैंसल", "strip",
    "स्ट्रिप", "पत्ता", "पत्ते", "tablet", "टैबलेट", "गोली", "चाहिए", "chahiye",
    "बताइए", "क्या", "kya", "what", "हेल्प", "help", "summary", "सारांश", "बस", "bas",
}


def is_only_fillers(text: str) -> bool:
    """"हेलो" / "हाँ जी": nothing but greeting or filler words."""
    tokens = [fold_latin(token) for token in normalize_text(text).split()]
    return bool(tokens) and all(token in _NAME_FILLERS for token in tokens)


_GREETING_WORDS = {"hello", "हेलो", "हैलो", "hallo", "hi", "हाय", "नमस्ते", "namaste", "namaskar", "नमस्कार"}


def is_only_greeting(text: str) -> bool:
    """"हेलो" / "नमस्ते जी": a greeting and nothing else. "हाँ जी" is a yes."""
    tokens = [fold_latin(token) for token in normalize_text(text).split()]
    return (
        bool(tokens)
        and any(token in _GREETING_WORDS for token in tokens)
        and all(token in _NAME_FILLERS and token not in _AFFIRMATIVE_WORDS for token in tokens)
    )


def extract_caller_name(text: str) -> str | None:
    """The caller's name from a short answer to "आपका नाम बताइए", else None."""
    tokens = normalize_text(text).split()
    if not tokens or len(tokens) > 8 or any(ch.isdigit() for ch in text):
        return None
    folded = [fold_latin(token) for token in tokens]
    if any(token in _NOT_A_NAME or token in NEGATIVE_WORDS for token in folded):
        return None
    if extract_quantity(text) is not None or spoken_hundreds(text) or quantity_values(text):
        return None
    if any(token in _HUNDREDS_DIGITS or token in _HUNDRED_WORDS or token in _TENS_WORDS for token in folded):
        return None  # "छह सौ पचास": a strength, not a name
    name = [t for t, f in zip(tokens, folded) if f not in _NAME_FILLERS]
    if not name or len(name) > 6:
        return None
    if not all(re.fullmatch(r"[A-Za-z.'-]+|[\u0900-\u097F]+", part) for part in name):
        return None  # "ਹਾਂ" (Gurmukhi) from a mis-detected language
    return " ".join(part if not part.isascii() else part.capitalize() for part in name)

STRENGTH_ONLY_WORDS = {
    "wala", "wali", "wale", "वाला", "वाली", "वाले", "chahiye", "चाहिए", "चाहिये",
    "mg", "एमजी", "ml", "please", "ji", "जी", "milligram", "milligrams",
} | set(_HUNDREDS_DIGITS) | _HUNDRED_WORDS | set(_TENS_WORDS)


# A plain "yes" to "क्या आपको BRUFEN 200MG की 2 स्ट्रिप चाहिए?".
_AFFIRMATIVE_WORDS = {
    "हाँ", "हां", "हा", "haan", "han", "ha", "yes", "yeah", "yep", "ok", "okay",
    "ओके", "sahi", "सही", "theek", "thik", "ठीक", "bilkul", "बिल्कुल", "correct",
    "right", "confirm", "कन्फर्म", "कंफर्म",
}
_AFFIRMATIVE_FILLERS = {
    "ji", "जी", "hai", "है", "chahiye", "चाहिए", "चाहिये", "please", "sir", "सर",
    "kar", "करो", "karo", "kardo", "कर", "dijiye", "दीजिए",
}


# The caller says the order is complete. "बस" / "नहीं" / "इतना ही" are
# covered by is_nothing_more; these are the phrases it does not cover.
DONE_PHRASES = (
    "हो गया", "हो गई", "हो गए", "ho gaya", "ho gya", "ho gayi", "ऑर्डर पूरा", "order pura",
    "order poora", "order complete", "order done", "that's all", "thats all", "that is all",
    "इतनी ही", "इतने ही", "itna hi", "और कुछ नहीं", "aur kuch nahi",
)


def is_done_request(text: str) -> bool:
    """The order is complete ("बस", "हो गया", "ऑर्डर पूरा", "that's all").

    Short phrases only: "BRUFEN 400 हो गया तो DOLO भी" is still dictation.
    """
    if is_nothing_more(text):
        return True
    normalized = normalize_text(text)
    return len(normalized.split()) <= 6 and _contains_any(normalized, DONE_PHRASES)


def is_plain_affirmative(text: str) -> bool:
    tokens = [fold_latin(token) for token in normalize_text(text).split()]
    if not tokens or not any(token in _AFFIRMATIVE_WORDS for token in tokens):
        return False
    return all(token in _AFFIRMATIVE_WORDS or token in _AFFIRMATIVE_FILLERS for token in tokens)


# "कन्फर्म" as Whisper writes it on phone audio: CONFIRM, conform, kanfum and,
# in live calls 2026-11-20/21, "GUNFORM" and "PANFAM".
_CONFIRM_LIKE = re.compile(r"^[bcgkps]?h?[aeiou]{1,2}nf(?:[aeiou]{1,2})r?m(?:ed|d)?$")
_CONFIRM_FILLERS = {
    "karo", "kar", "kardo", "do", "dijiye", "please", "order", "ji", "जी", "हाँ",
    "हां", "haan", "han", "yes", "ok", "okay", "it", "the", "करो", "कर", "दो",
    "ऑर्डर", "दीजिए", "karu", "karun", "karoon", "kru", "kro",
    # Polite imperatives: "ऑर्डर कन्फर्म कीजिए". ("कर दूँ" is a question, not a go-ahead.)
    "करें", "कीजिए", "करिए", "दें", "karen", "kijiye",
}


def sounds_like_confirm(text: str) -> bool:
    """A short reply that sounds like "confirm" (asked for right before)."""
    tokens = [fold_latin(token) for token in normalize_text(text).split()]
    if not tokens or len(tokens) > 4:
        return False
    if not any(_CONFIRM_LIKE.match(token) or token in {"कन्फर्म", "कंफर्म", "कनफर्म"} for token in tokens):
        return False
    return all(
        _CONFIRM_LIKE.match(token) or token in _CONFIRM_FILLERS or token in {"कन्फर्म", "कंफर्म", "कनफर्म"}
        for token in tokens
    )


# Words of a yes / confirm reply. Any other word that could be a medicine
# name, or a count, means the sentence is not a bare go-ahead.
_CONFIRM_TALK = frozenset(
    token
    for phrase in (*CONFIRM_PHRASES, *_AFFIRMATIVE_WORDS, *_AFFIRMATIVE_FILLERS, *_CONFIRM_FILLERS,
                   *GREETING_WORDS, "सर", "sir", "भैया", "bhaiya", "please", "प्लीज", "प्लीज़", "जी", "ji")
    for token in normalize_text(phrase).split()
)
