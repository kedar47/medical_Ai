
import re
import unicodedata
from dataclasses import dataclass
from typing import Any


NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "ek": 1,
    "do": 2,
    "teen": 3,
    "char": 4,
    "chaar": 4,
    "panch": 5,
    "paanch": 5,
    "एक": 1,
    "दो": 2,
    "तीन": 3,
    "चार": 4,
    "पांच": 5,
    "पाँच": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "chhe": 6, "che": 6, "saat": 7, "aath": 8, "nau": 9, "das": 10,
    "छह": 6, "छः": 6, "छे": 6, "सात": 7, "आठ": 8, "नौ": 9, "दस": 10,
}

UNITS = {
    "strips": "STRIP",
    "strip": "STRIP",
    "स्ट्रिप": "STRIP",
    "पत्ते": "STRIP",
    "पते": "STRIP",
    "पत्ती": "STRIP",
    "पट्टी": "STRIP",
    "tablets": "TABLET",
    "tablet": "TABLET",
    "गोलियाँ": "TABLET",
    "गोलियां": "TABLET",
    "गोली": "TABLET",
    "bottles": "BOTTLE",
    "bottle": "BOTTLE",
    "बोतल": "BOTTLE",
    "boxes": "BOX",
    "box": "BOX",
}

# One vocabulary with the rest of the voice code (intent.UNIT_ALIASES).
from app.services.voice.intent import QUANTITY_WORDS, UNIT_ALIAS_LOOKUP  # noqa: E402

NUMBER_WORDS = {**NUMBER_WORDS, **{w: n for w, n in QUANTITY_WORDS.items() if w not in {"a", "an"}}}
UNITS = {**UNITS, **{alias: unit.value for alias, unit in UNIT_ALIAS_LOOKUP.items()}}

UPDATE_MARKERS = (
    "quantity",
    "update",
    "change",
    "modify",
    "increase",
    "decrease",
    "instead",
    "kar do",
    "kardo",
    "badal",
    "badhao",
    "nahi",
    "nahin",
    "मात्रा",
    "बदल",
    "कर दो",
    "नहीं",
    "बढ़ा",
    "घटा",
)

NUMBER_PART = "|".join(
    re.escape(word)
    for word in sorted(NUMBER_WORDS, key=len, reverse=True)
)

UNIT_PART = "|".join(
    re.escape(unit)
    for unit in sorted(UNITS, key=len, reverse=True)
)

QUANTITY_PATTERN = re.compile(
    rf"(?<!\w)(\d+|{NUMBER_PART})"
    rf"\s*({UNIT_PART})(?!\w)",
    re.IGNORECASE,
)

STRENGTH_PATTERN = re.compile(
    r"(?<!\w)(\d+(?:\.\d+)?)"
    r"\s*(mcg|mg|ml|gm|g)(?!\w)",
    re.IGNORECASE,
)

# Strength must appear directly after the medicine
# name, e.g. "Brufen 400 ki quantity..."
REQUESTED_STRENGTH_PATTERN = re.compile(
    r"^\s*(\d+(?:\.\d+)?)"
    r"\s*(mcg|mg|ml|gm|g)?"
    r"(?=\s|$|[.,])",
    re.IGNORECASE,
)


def normalize(text: str) -> str:
    return " ".join(
        unicodedata.normalize("NFKC", text)
        .casefold()
        .split()
    )


@dataclass
class CorrectionResult:
    intent: str
    item_id: Any | None = None
    medicine_id: str | None = None
    quantity: int | None = None
    unit: str | None = None
    message: str = ""


# "चार की जगह सात", "4 से 7 कर दो", "quantity बढ़ा दो": a change for sure.
STRONG_UPDATE = re.compile(
    r"जगह|instead|jagah|jagha|बदल|badal|change|update|modify|increase|decrease|quantity|मात्रा|बढ़ा|घटा|badha|ghata"
    r"|(?<!\w)(?:\d+|" + "|".join(re.escape(w) for w in NUMBER_WORDS) + r")\s+(?:से|se|to)\s+(?:\d+|"
    + "|".join(re.escape(w) for w in NUMBER_WORDS) + r")(?!\w)",
    re.IGNORECASE,
)
# "सीरोम 500 के चार पत्ते ऐड कर दो" / "... भी जोड़ दो" / "... भी चाहिए": a new item.
ADD_REQUEST = re.compile(r"ऐड|एड|(?<!\w)add(?!\w)|जोड़|jod|भी\s+(?:चाहिए|दे|दो|लिख)|(?<!\w)bhi(?!\w)", re.IGNORECASE)


def is_strong_correction(text: str) -> bool:
    """"की जगह", "4 से 7", "quantity": a change even after "हाँ हाँ"."""
    return bool(STRONG_UPDATE.search(normalize(text)))


def is_correction_request(text: str) -> bool:
    value = normalize(text)
    if STRONG_UPDATE.search(value):
        return True
    if ADD_REQUEST.search(value):
        return False

    return any(
        marker in value
        for marker in UPDATE_MARKERS
    )


_NEW_AFTER = re.compile(
    r"(?:जगह|instead|jagah|jagha|से|se|to)\s+(\d+|" + "|".join(re.escape(w) for w in sorted(NUMBER_WORDS, key=len, reverse=True)) + r")(?!\w)",
    re.IGNORECASE,
)


def parse_quantity(text: str):
    value = normalize(text)
    new = _NEW_AFTER.search(value)
    if new is not None:
        # "चार की जगह सात पत्ते" / "4 से 7 कर दो": the number after is the new one.
        raw = new.group(1)
        unit_match = QUANTITY_PATTERN.match(value, new.start(1))
        return (int(raw) if raw.isdigit() else NUMBER_WORDS.get(raw)), (
            UNITS.get(unit_match.group(2)) if unit_match else None)
    matches = list(QUANTITY_PATTERN.finditer(value))

    if not matches:
        return None, None

    values = []
    for found in matches:
        raw = found.group(1)
        quantity = int(raw) if raw.isdigit() else NUMBER_WORDS.get(raw)
        if quantity is not None and quantity not in values:
            values.append(quantity)
    if len(values) > 1:
        return None, None

    match = matches[-1]

    raw_number = match.group(1)
    raw_unit = match.group(2)

    quantity = (
        int(raw_number)
        if raw_number.isdigit()
        else NUMBER_WORDS.get(raw_number)
    )

    return quantity, UNITS.get(raw_unit)


def extract_catalogue_strength(description: str):
    match = STRENGTH_PATTERN.search(
        normalize(description)
    )

    if not match:
        return None

    return (
        match.group(1),
        match.group(2),
    )


def get_requested_strength(
    text: str,
    medicine_name: str,
):
    value = normalize(text)
    name = normalize(medicine_name)

    # Match the full medicine name at word boundaries.
    pattern = re.compile(
        rf"(?<!\w){re.escape(name)}(?!\w)"
    )

    match = pattern.search(value)

    if not match:
        return False, None

    remaining = value[match.end():]

    strength_match = REQUESTED_STRENGTH_PATTERN.match(
        remaining
    )

    if strength_match is None:
        return True, None

    return True, (
        strength_match.group(1),
        strength_match.group(2),
    )


def detect_correction(
    text: str,
    draft_items: list[dict],
) -> CorrectionResult:

    # Step 1: Check correction intent.
    if not is_correction_request(text):
        return CorrectionResult(
            intent="NOT_UPDATE"
        )

    # Step 2: Parse new quantity.
    quantity, unit = parse_quantity(text)

    if quantity is None:
        return CorrectionResult(
            intent="CLARIFY_QUANTITY",
            message=(
                "Please specify the new quantity "
                "and unit."
            ),
        )

    if quantity <= 0:
        return CorrectionResult(
            intent="INVALID_QUANTITY",
            message="Quantity must be positive.",
        )

    # Step 3: Match against existing draft items.
    candidates = []

    for item in draft_items:
        medicine_name = item.get("medicine_name", "")

        found, requested_strength = (
            get_requested_strength(
                text,
                medicine_name,
            )
        )

        if not found:
            continue

        catalogue_strength = (
            extract_catalogue_strength(
                item.get("description", "")
            )
        )

        # Customer specified a strength.
        if requested_strength is not None:
            if catalogue_strength is None:
                continue

            req_value, req_unit = requested_strength
            cat_value, cat_unit = catalogue_strength

            # Compare strength numbers numerically:
            # 400 == 400, but 400 != 200.
            try:
                same_value = (
                    float(req_value) == float(cat_value)
                )
            except ValueError:
                same_value = False

            if not same_value:
                continue

            # If customer said "400mg", ensure
            # catalogue unit also matches.
            if req_unit is not None:
                if req_unit != cat_unit:
                    continue

        candidates.append(item)

    # Step 4: No matching draft item.
    if len(candidates) == 0:
        return CorrectionResult(
            intent="CLARIFY_MEDICINE",
            message=(
                "I could not identify the existing "
                "medicine. Please specify its exact "
                "name and strength."
            ),
        )

    # Step 5: Multiple variants remain ambiguous.
    if len(candidates) > 1:
        return CorrectionResult(
            intent="CLARIFY_MEDICINE",
            message=(
                "Multiple medicine variants match. "
                "Please specify the exact strength."
            ),
        )

    # Step 6: Return a validated update action.
    item = candidates[0]

    return CorrectionResult(
        intent="UPDATE_ITEM",
        item_id=item["id"],
        medicine_id=item["medicine_id"],
        quantity=quantity,
        unit=unit,
        message="Quantity update recognized.",
    )
