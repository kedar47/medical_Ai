# Medora voice hotfixes (2026-12-11)

Exact find/replace edits. Apply them in this order, then run the existing test
suite plus `tests/test_hotfixes_2026_12_11.py`. Each FIND block is copied
from the current code and matches exactly one place.

These hotfixes stop the worst failures now. They do not replace the planned
rewrite of the conversation core.

| # | Fixes | Files |
|---|-------|-------|
| 1 | Tablet ordered in boxes, bottle in strips, on any path | new `pack_rules.py`, `order_service.py`, `voice_service.py` |
| 2 | Whole list lost when it contains "नहीं" or "कर दो"; a new item read as a correction | `voice_service.py` |
| 3 | "हाँ / ठीक है / ok" + a medicine confirms the order and drops the medicine | `voice/intent.py` |
| 4 | Fuzzy "GUNFORM" places the order without a clear yes | `voice_service.py` |
| 5 | Unit words missing in some parsers ("डब्बे", "पत्ता", "बॉटल") | `voice/quantity_correction.py`, `voice_service.py` |
| 6 | LLM list split thrown away over byte-level differences | `voice/order_extractor.py` |
| 7 | (optional) catalogue loaded dozens of times per turn | `matching_service.py` |

---

## 1. Pack rules enforced in the order domain

### 1a. New file
Copy `pack_rules.py` to `app/services/pack_rules.py` and
`audit_pack_units.py` to `scripts/audit_pack_units.py`. Run the audit on the
real catalogue and check the output with the pharmacy before deploying.

### 1b. `app/services/order_service.py`

Imports. FIND:
```python
import hashlib
import json
import secrets
```
REPLACE:
```python
import hashlib
import json
import logging
import secrets
```

FIND:
```python
from app.repositories.order_repository import OrderRepository
```
REPLACE:
```python
from app.repositories.order_repository import OrderRepository
from app.services.pack_rules import allowed_units
```

FIND:
```python
ACTIVE_STATUS = SessionStatus.ACTIVE.value
```
REPLACE:
```python
logger = logging.getLogger(__name__)

ACTIVE_STATUS = SessionStatus.ACTIVE.value
```

`add_item`. FIND:
```python
        unit = _unit_value(payload.unit)
        self._validate_quantity(payload.quantity)
        existing = self.repository.find_item(
```
REPLACE:
```python
        unit = _unit_value(payload.unit)
        self._validate_quantity(payload.quantity)
        self._validate_unit(medicine, unit)
        existing = self.repository.find_item(
```

`update_item`. FIND:
```python
        if unit not in VALID_UNITS:
            self.db.rollback()
            raise OrderError(400, "Invalid order unit.")

        if quantity == item.quantity and unit == item.unit:
```
REPLACE:
```python
        if unit not in VALID_UNITS:
            self.db.rollback()
            raise OrderError(400, "Invalid order unit.")
        if unit != item.unit:
            self._validate_unit(item.medicine, unit)

        if quantity == item.quantity and unit == item.unit:
```

New method. FIND:
```python
    def _clear_confirmation(self, session: OrderSession) -> None:
```
REPLACE:
```python
    def _validate_unit(self, medicine, unit: str) -> None:
        """A strip tablet is never ordered in boxes, a bottle never in strips.

        Status 422 tells the voice layer to ask the count in the right pack.
        An unknown pack is allowed and logged so the rules can be extended.
        """
        allowed = allowed_units(medicine.medicine_name, medicine.description)
        if allowed is None:
            logger.warning("order.unit.unknown_pack medicine_id=%s unit=%s", medicine.medicine_id, unit)
            return
        if OrderUnit(unit) not in allowed:
            raise OrderError(
                422,
                f"{medicine.medicine_name} is sold by "
                f"{'/'.join(sorted(u.value for u in allowed))}, not {unit}.",
            )

    def _clear_confirmation(self, session: OrderSession) -> None:
```

### 1c. `voice_service.py`: ask in the right pack instead of failing

Import. FIND:
```python
from app.services.order_service import OrderService
```
REPLACE:
```python
from app.services.order_service import OrderService
from app.services.pack_rules import allowed_units
```

In `_add_candidate_once`. FIND:
```python
        except OrderError:
            state.pending = VoicePendingState(
                kind="quantity",
                medicine_id=candidate.medicine_id,
                medicine_name=candidate.medicine_name,
                description=candidate.description,
                quantity=None,
                unit=None,
            )
```
REPLACE:
```python
        except OrderError as exc:
            if exc.status_code == 422:
                # The catalogue sells it in another pack ("15'S" tablets asked
                # in boxes): ask the count in that pack. Nothing is added.
                allowed = allowed_units(candidate.medicine_name, candidate.description) or frozenset()
                natural = default_unit_for(candidate.description)
                ask = natural if natural in allowed else next(iter(sorted(allowed, key=lambda u: u.value)), None)
                state.pending = VoicePendingState(
                    kind="quantity", medicine_id=candidate.medicine_id,
                    medicine_name=candidate.medicine_name, description=candidate.description,
                    quantity=None, unit=ask,
                )
                logger.info("voice.unit.rejected medicine_id=%s asked=%s", candidate.medicine_id,
                            ask.value if ask else "-")
                name = spoken_name(candidate)
                head = _text(f"{name} {_unit_label(ask, 'hi')} में आती है। ",
                             f"{name} comes in {_PLURAL_EN[ask.value]}. ", language) if ask else ""
                return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language,
                                 assistant_text=head + self._quantity_prompt(candidate, None, ask, language))
            state.pending = VoicePendingState(
                kind="quantity",
                medicine_id=candidate.medicine_id,
                medicine_name=candidate.medicine_name,
                description=candidate.description,
                quantity=None,
                unit=None,
            )
```

Safety net for the update paths (`_handle_update`, `_update_several`, ...),
which can now get a 422. Without it the call would end with a server error.
In `process_text`, FIND:
```python
        draft = self._handle_utterance(
            voice, state, payload.text, language, parsed=parsed
        )
```
REPLACE:
```python
        try:
            draft = self._handle_utterance(
                voice, state, payload.text, language, parsed=parsed
            )
        except OrderError as exc:
            if exc.status_code != 422:
                raise
            logger.info("voice.unit.rejected_update")
            draft = TurnDraft(intent=VoiceIntent.UPDATE_ITEM, language=language, assistant_text=_text(
                "यह दवा उस पैक में नहीं आती, इसलिए कुछ नहीं बदला। पैक के साथ बताइए, जैसे तीन पत्ते या दो बोतल।",
                "That medicine does not come in that pack, so nothing was changed. "
                "Say the pack too, for example three strips or two bottles.", language))
```

---

## 2. "नहीं" / "कर दो" no longer wipe out a list

`quantity_correction.UPDATE_MARKERS` contains `नहीं`, `nahi`, `कर दो`,
`kar do`. So `is_correction_request` is true for most Hindi orders, and today:

- `_split_medicines` and `_extract_list` refuse to split such a sentence, so a
  10-item list ending in "कर दो", or with one "X नहीं चाहिए" in it, goes whole
  into `_handle_update` and nothing is added;
- "सीरोम 500 के 4 पत्ते कर दो" for a medicine not in the cart is read as a
  correction and answered "किस दवा की मात्रा बदलनी है".

The fix: only strong markers ("की जगह", "4 से 7", "मात्रा", "change") stop
a list split; a weak marker changes the order only when the sentence names a
medicine that is already in the cart.

`voice_service.py`, in `_split_medicines`. FIND:
```python
        if is_correction_request(text) or self._CONTINUE_ORDER.search(text):
```
REPLACE:
```python
        if is_strong_correction(text) or self._CONTINUE_ORDER.search(text):
```

In `_extract_list`. FIND:
```python
                or sounds_like_confirm(text) or is_correction_request(text)):
```
REPLACE:
```python
                or sounds_like_confirm(text) or is_strong_correction(text)):
```

In `_handle_text`. FIND:
```python
            and (parsed.intent not in control_intents or is_strong_correction(text))
        ):
```
REPLACE:
```python
            and (parsed.intent not in control_intents or is_strong_correction(text))
            and (is_strong_correction(text) or self._mentions_cart_item(voice, text))
        ):
```

New method. FIND:
```python
    def _explicit_add_request(self, text: str) -> bool:
```
REPLACE:
```python
    def _mentions_cart_item(self, voice, text: str) -> bool:
        """A weak correction word ("कर दो", "नहीं") changes the order only when
        the sentence names a medicine already in it, or the last / nth item.
        "सीरोम 500 के 4 पत्ते कर दो" with no CEROM in the cart is a new item."""
        cart = {brand_key(i.medicine.medicine_name) for i in voice.order_session.items if i.medicine is not None}
        if not cart:
            return False
        said = self.matching.brands_in_utterance(text) | {
            brand_key(c.medicine_name) for c in self.matching.suggestions_from_utterance(text)}
        return bool(said & cart) or mentions_last_item(text) or extract_ordinal(text) is not None

    def _explicit_add_request(self, text: str) -> bool:
```

---

## 3. "हाँ" + a medicine is not a confirmation

`_detect_intent` returns CONFIRM_ORDER for any sentence containing a weak
yes ("हाँ", "ठीक है", "ok") unless it also has "ऐड/जोड़/भी". So
"हाँ डोलो 650 के 2 पत्ते" after the read-back placed the order without DOLO;
inside a list it also stopped the list (`_LIST_STOPPING_INTENTS`).

`app/services/voice/intent.py`. FIND:
```python
def _detect_intent(normalized_text: str, has_item_signal: bool) -> VoiceIntent:
```
REPLACE:
```python
def _detect_intent(normalized_text: str, has_item_signal: bool, real_item: bool = False) -> VoiceIntent:
```

FIND:
```python
            or (has_item_signal and _contains_any(normalized_text, _STRONG_ADD_MARKERS))
        )
    ):
        return VoiceIntent.CONFIRM_ORDER
```
REPLACE:
```python
            or (has_item_signal and _contains_any(normalized_text, _STRONG_ADD_MARKERS))
        )
    ) and not (
        # "हाँ डोलो 650 के 2 पत्ते": a yes word next to a count or a name is
        # dictation, never the go-ahead for the order.
        real_item and is_weak_confirm_only(normalized_text)
    ):
        return VoiceIntent.CONFIRM_ORDER
```

In `DeterministicIntentParser.parse`. FIND:
```python
        has_item_signal = bool(medicine_query or medicine_id or quantity or unit)
        intent = _detect_intent(normalized, has_item_signal)
```
REPLACE:
```python
        has_item_signal = bool(medicine_query or medicine_id or quantity or unit)
        name_words = [t for t in (medicine_query or "").split() if t not in _CONFIRM_TALK]
        real_item = bool(quantity or medicine_id or name_words)
        intent = _detect_intent(normalized, has_item_signal, real_item)
```

At the very end of the file (after `sounds_like_confirm`), add:
```python
# Words of a yes / confirm reply. Any other word that could be a medicine
# name, or a count, means the sentence is not a bare go-ahead.
_CONFIRM_TALK = frozenset(
    token
    for phrase in (*CONFIRM_PHRASES, *_AFFIRMATIVE_WORDS, *_AFFIRMATIVE_FILLERS, *_CONFIRM_FILLERS,
                   *GREETING_WORDS, "सर", "sir", "भैया", "bhaiya", "please", "प्लीज", "प्लीज़", "जी", "ji")
    for token in normalize_text(phrase).split()
)
```

---

## 4. A sound-alike of "confirm" asks once instead of placing the order

`voice_service.py`, in `_handle_text`. FIND:
```python
            # lost at the last step. Only right after the read-back.
            return self._handle_confirm(voice, state, language)
```
REPLACE:
```python
            # lost at the last step. Only right after the read-back.
            if re.search(r"(?<!\S)(?:confirm|confirmed|कन्फर्म|कंफर्म|कनफर्म)(?!\S)", normalize_text(text)):
                return self._handle_confirm(voice, state, language)
            # "GUNFORM" / "PANFAM" only sound like it. The final, irreversible
            # step is never taken on a guess: one short yes/no first.
            logger.info("voice.confirm.sound_alike_asked")
            return TurnDraft(intent=VoiceIntent.SHOW_SUMMARY, language=language, assistant_text=_text(
                "क्या ऑर्डर कन्फर्म कर दूँ? हाँ या नहीं बोलें।",
                "Shall I confirm the order? Please say yes or no.", language))
```

---

## 5. One unit and number vocabulary

`quantity_correction.py` had its own short lists (no "डब्बे", "पत्ता",
"बॉटल", "बीस"), so "डोलो को 3 डब्बे कर दो" was not understood.

`app/services/voice/quantity_correction.py`. FIND:
```python
UPDATE_MARKERS = (
```
REPLACE:
```python
# One vocabulary with the rest of the voice code (intent.UNIT_ALIASES).
from app.services.voice.intent import QUANTITY_WORDS, UNIT_ALIAS_LOOKUP  # noqa: E402

NUMBER_WORDS = {**NUMBER_WORDS, **{w: n for w, n in QUANTITY_WORDS.items() if w not in {"a", "an"}}}
UNITS = {**UNITS, **{alias: unit.value for alias, unit in UNIT_ALIAS_LOOKUP.items()}}

UPDATE_MARKERS = (
```

`voice_service.py`: the two list-splitting regexes lacked "डब्बे", "बॉक्स"
and others. Longer forms come first so "बोतलें" is never cut to "बोतल".
FIND:
```python
    _PACK_WORD = (
        r"(?:पत्ते|पत्ता|पत्ती|पट्टे|स्ट्रिप|strips?|बोतल|बोतलें|बॉटल|bottles?|डिब्बे|डिब्बा|गोली|गोलियां|tablets?)"
    )
```
REPLACE:
```python
    _PACK_WORD = (
        r"(?:पत्ते|पत्ता|पत्ती|पट्टे|पट्टी|स्ट्रिप्स|स्ट्रिप|strips?|बोतलें|बोतल|बॉटल्स|बॉटल|बोटल|bottles?"
        r"|डिब्बे|डिब्बा|डब्बों|डब्बे|डब्बा|बॉक्स|box(?:es)?|गोलियां|गोलियाँ|गोली|tablets?)"
    )
```

FIND:
```python
    _UNIT_AFTER = r"\s*(?:के\s+|ke\s+)?(?:पत्ते|पत्ता|पत्ती|स्ट्रिप|strips?|patte|patta|बोतल|bottles?|गोली|goli|tablets?|डिब्बे|डिब्बा|box)(?!\w)"
```
REPLACE:
```python
    _UNIT_AFTER = (r"\s*(?:के\s+|ke\s+)?(?:पत्ते|पत्ता|पत्ती|पट्टे|पट्टी|स्ट्रिप्स|स्ट्रिप|strips?|patte|patta|बोतलें|बोतल|"
                   r"बॉटल|bottles?|गोलियां|गोली|goli|tablets?|डिब्बे|डिब्बा|डब्बे|डब्बा|बॉक्स|box(?:es)?)(?!\w)")
```

---

## 6. Keep the LLM list split when only the bytes differ

`pieces_from` throws away the whole LLM answer when one piece is not a byte-exact
substring. The model often writes "ज़" as one code point where Sarvam STT
writes two, or changes letter case, so lists fell back to the regex splitter.

`app/services/voice/order_extractor.py`. FIND:
```python
import time
```
REPLACE:
```python
import time
import unicodedata
```

FIND:
```python
def _squash(text: str) -> str:
    return " ".join(re.sub(r"[,।]", " ", text).split())
```
REPLACE:
```python
_ZERO_WIDTH = re.compile("[\u200b-\u200d\u2060\ufeff]")


def _squash(text: str) -> str:
    # Same letters, different bytes: NFC and no zero-width marks before comparing.
    text = unicodedata.normalize("NFC", _ZERO_WIDTH.sub("", text))
    return " ".join(re.sub(r"[,।?!]", " ", text).split())
```

FIND:
```python
        if heard not in spoken:
            return None
```
REPLACE:
```python
        if heard.casefold() not in spoken.casefold():
            logger.info("voice.extractor.piece_rejected piece_len=%s", len(heard))
            logger.debug("voice.extractor.piece_rejected piece=%r", heard)
            return None
```

---

## 7. (Optional) Load the catalogue once, not dozens of times per turn

`list_all_active()` is called in `latinize`, `near_brand` (twice),
`brands_in_utterance`, `suggestions_from_utterance`, `score_candidates`,
`search`, `same_brand` and many voice helpers, often inside loops. Measure
first: log the time of each `process_text` call. Apply this only if turns are
slow (say over 1 second), because slow replies make callers talk over the
agent and split one sentence across two turns.

Plain snapshots are cached, never ORM objects, because those expire on every
commit and would cost one query each to reload.

`app/services/matching_service.py`. FIND:
```python
import re
import unicodedata
```
REPLACE:
```python
import re
import time
import unicodedata
from dataclasses import dataclass
```

FIND:
```python
def _candidate(
    medicine: Medicine, match_type: str
) -> MedicineMatchCandidate:
```
REPLACE:
```python
@dataclass(frozen=True)
class CatalogueRow:
    medicine_id: str
    medicine_name: str
    description: str | None
    is_active: bool = True


_CATALOGUE: dict = {"at": float("-inf"), "rows": ()}


def _cached_catalogue(load, ttl: float) -> list[CatalogueRow]:
    now = time.monotonic()
    if now - _CATALOGUE["at"] > ttl:
        rows = tuple(CatalogueRow(m.medicine_id, m.medicine_name, m.description, m.is_active) for m in load())
        _CATALOGUE.update(rows=rows, at=now)
    return list(_CATALOGUE["rows"])


def _candidate(
    medicine: Medicine, match_type: str
) -> MedicineMatchCandidate:
```

In `MedicineMatchingService.__init__`. FIND:
```python
        self.repository = MedicineRepository(db)

    def _aliases(self) -> dict[str, str]:
```
REPLACE:
```python
        self.repository = MedicineRepository(db)
        # Set CATALOGUE_CACHE_SECONDS=0 in tests that add medicines mid-test.
        ttl = float(getattr(self.settings, "catalogue_cache_seconds", 60))
        load = self.repository.list_all_active
        self.repository.list_all_active = lambda: _cached_catalogue(load, ttl)

    def _aliases(self) -> dict[str, str]:
```

---

## Verify

1. `pytest tests/test_hotfixes_2026_12_11.py`: all pass.
2. The existing suite: anything that fails now was relying on the old
   behaviour. Read each failure before changing a test. A test expecting
   "X के 3 पत्ते कर दो" to be a correction when X is not in the cart, for
   example, encoded the bug.
3. Replay the real failing calls (12-item call and APDROP/ARACHITOL call of
   2026-12-11) turn by turn through `process_text` and compare the final cart
   with what the caller asked for. This is the test that matters.