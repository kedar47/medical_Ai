from dataclasses import replace
import base64
import importlib.util
import logging
import re
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.enums import (
    OrderUnit,
    SessionStatus,
    VoiceIntent,
    VoiceSessionStatus,
)
from app.core.exceptions import OrderError, VoiceError
from app.core.medicine_aliases import SPOKEN_BRAND_WORDS
from app.database.models import OrderItem, OrderSession, VoiceSession, utc_now
from app.repositories.medicine_repository import MedicineRepository
from app.repositories.order_repository import OrderRepository
from app.repositories.voice_repository import VoiceRepository
from app.schemas.matching import MedicineMatchCandidate
from app.schemas.order import (
    OrderConfirmationRequest,
    OrderItemAdd,
    OrderItemUpdate,
    OrderSessionCreate,
    OrderSessionRead,
    OrderSummaryRead,
)
from app.schemas.voice import (
    VoiceCandidateRead,
    VoiceComponentRead,
    VoiceOrderSummaryRead,
    VoiceSessionCreate,
    VoiceSessionRead,
    VoiceStatusRead,
    VoiceTranscriptRead,
    VoiceTTSRead,
    VoiceTurnRequest,
    VoiceTurnResponse,
)
from app.services.matching_service import MedicineMatchingService, brand_key, normalize_text, phonetic_key
from app.services.medicine_attributes import (
    MedicineAttributes,
    attributes_from_candidate,
    attributes_from_text,
    not_found_text,
    pack_size_tokens,
    select_strict_candidate,
    spoken_name,
    strictly_matches,
)
from app.services.order_service import OrderService
from app.services.pack_rules import allowed_units
from app.services.voice import build_intent_parser, build_stt, build_tts
from app.services.voice.intent import (
    without_do_verb,
    DO_AS_ENGLISH_WORDS,
    ORDINAL_WORDS,
    QUANTITY_WORDS,
    STRENGTH_ONLY_WORDS,
    DeterministicIntentParser,
    first_quantity_word,
    fold_latin,
    clean_medicine_query,
    is_plain_affirmative,
    is_plain_negative,
    is_skip_request,
    is_done_request,
    _AFFIRMATIVE_WORDS,
    _SKIP_PATTERN,
    is_nothing_more,
    extract_caller_name,
    is_only_greeting,
    is_only_fillers,
    sounds_like_confirm,
    normalize_spoken_strengths,
    split_spoken_hundreds,
    spoken_hundreds,
    contains_medicine_id,
    description_strength_tokens,
    detect_language,
    extract_ordinal,
    extract_quantity,
    extract_quantity_unit,
    extract_strength_tokens,
    has_ambiguous_quantity,
    has_ambiguous_quantity_answer,
    mentions_last_item,
    mentions_skip,
    quantity_values,
)
from app.services.voice.types import (
    IntentParser,
    ParsedIntent,
    SpeechToText,
    SynthesizedAudio,
    TextToSpeech,
    OrderRequest,
    TurnDraft,
    VoicePendingState,
    VoiceState,
)

from app.services.voice.order_extractor import build_order_extractor
from app.services.voice.understanding import build_turn_reader
from app.services.voice.quantity_correction import detect_correction, is_correction_request, is_strong_correction, parse_quantity
from pydantic import ValidationError

logger = logging.getLogger(__name__)

# Order collecting: after medicines are added the agent only says "go on".
# It never asks "या ऑर्डर कन्फर्म करूँ?" after every batch: callers reading a
# long list were interrupted and a "हाँ" to it read the order back half-way.
# The order ends only when the caller says so ("बस", "हो गया", "ऑर्डर पूरा",
# "कन्फर्म करो") or says "हाँ" to "क्या ऑर्डर पूरा हो गया?".
_COLLECT_NEXT_HI = "आगे बताइए।"
_COLLECT_NEXT_EN = "Go on, tell me the next medicine."
COLLECT_ACK_ENDINGS = (_COLLECT_NEXT_HI, _COLLECT_NEXT_EN)

ACTIVE = VoiceSessionStatus.ACTIVE.value
CONFIRMED = VoiceSessionStatus.CONFIRMED.value
CANCELLED = VoiceSessionStatus.CANCELLED.value
ENDED = VoiceSessionStatus.ENDED.value
EXPIRED = VoiceSessionStatus.EXPIRED.value
ORDER_CONFIRMATION_SOURCE = "VOICE_DEMO"
CONFIRMATION_RESPONSE = {
    "hi": "आपका ऑर्डर कन्फर्म हो गया है। धन्यवाद।",
    "en": "Your order is confirmed. Thank you.",
}

UNIT_LABELS_HI = {
    OrderUnit.TABLET: "गोली",
    OrderUnit.STRIP: "स्ट्रिप",
    OrderUnit.BOTTLE: "बोतल",
    OrderUnit.BOX: "डिब्बा",
    OrderUnit.UNIT: "यूनिट",
}


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)



_PACK_OF_TABLETS = re.compile(r"(?<!\w)\d+\s*['*]?\s*s(?!\w)", re.IGNORECASE)
_LIQUID = re.compile(r"(?<!\w)(?:syp|syrup|susp|suspension|oil)(?!\w)|^\s*\d+\s*ML\s*$", re.IGNORECASE)


# A cream, lotion or gel is counted in pieces (tubes), never strips. Balms and
# oils keep their own question (_add_candidate).
_TOPICAL = re.compile(r"(?<![A-Z])(?:CREAM|LOTION|GEL|OINT(?:MENT)?)(?![A-Z])", re.IGNORECASE)
_BOTTLE_PACK = re.compile(r"(?<![A-Z])(?:BOTT|BOTTLE|DROPS?)(?![A-Z])", re.IGNORECASE)
_GRAMS_ONLY = re.compile(r"^\s*\d+\s*(?:G|GM)\s*$", re.IGNORECASE)
_BOX_PACK = re.compile(r"(?<![A-Z])BOX(?:ES)?(?![A-Z])", re.IGNORECASE)


_BOTTLE_PACK = re.compile(r"(?<![A-Za-z])(?:BOTT|BOTTLE|DROPS?)(?![A-Za-z])", re.IGNORECASE)


_DIGIT_ORDINAL_WORDS = {"1": "पहला", "2": "दूसरा", "3": "तीसरा", "4": "चौथा", "5": "पांचवां",
                        "6": "छठा", "7": "सातवां"}
_DIGIT_ORDINAL = re.compile(r"(?<![\d.])([1-7])(?:ला|ली|रा|री|था|थी|वां|वाँ|ठा|ठी|st|nd|rd|th)(?=$|[\s,।.?!])")


def default_unit_for(description: str | None) -> OrderUnit | None:
    """Natural unit when the caller gives only a number: strips for a tablet
    pack ("15'S", "1*S"), bottles for a syrup or suspension, else ask."""
    description = description or ""
    if _TOPICAL.search(description):
        return OrderUnit.UNIT
    # Live call 2026-12-10: "112MG BOTT 100'S" is a bottle of 100, an eye
    # drop is a bottle, and a 15G gel is one piece, not strips.
    if _BOTTLE_PACK.search(description):
        return OrderUnit.BOTTLE
    if _GRAMS_ONLY.search(description):
        return OrderUnit.UNIT
    if _PACK_OF_TABLETS.search(description):
        return OrderUnit.STRIP
    if _LIQUID.search(description):
        return OrderUnit.BOTTLE
    return None

def _guess_unit(unit, candidate) -> OrderUnit:
    """Unit read out in a yes/no question. A cream said in पत्ते is read in
    its own unit (pieces), never as strips (live call 2026-12-10)."""
    if _TOPICAL.search(f"{candidate.medicine_name} {candidate.description or ''}") and unit in (
            OrderUnit.STRIP, OrderUnit.TABLET, None):
        return OrderUnit.UNIT
    return unit or default_unit_for(candidate.description) or OrderUnit.STRIP


def _text(hi: str, en: str, language: str) -> str:
    return hi if language == "hi" else en


# English number words as Sarvam writes them in Devanagari: "वेलेंटा फिफ्टी",
# "सिक्स हंड्रेड फिफ्टी". वन / एट are left alone (also Hindi words), and so is
# एटी: it is also the letters "AT" of a variant (AMLODAC-AT, live call 2026-12-09).
_DEVANAGARI_ENGLISH_UNITS = {
    "टू": 2, "थ्री": 3, "फोर": 4, "फ़ोर": 4, "फाइव": 5, "फ़ाइव": 5, "सिक्स": 6,
    "सेवन": 7, "नाइन": 9,
}
_DEVANAGARI_ENGLISH_TENS = {
    "टेन": 10, "ट्वेंटी": 20, "थर्टी": 30, "फोर्टी": 40, "फ़ोर्टी": 40, "फिफ्टी": 50,
    "फ़िफ़्टी": 50, "सिक्सटी": 60, "सेवेंटी": 70, "नाइंटी": 90,
    "ट्वेल्व": 12, "फिफ्टीन": 15, "ट्वेंटीफाइव": 25,
}
_DEVANAGARI_HUNDRED = {"हंड्रेड", "हन्ड्रेड", "हंड्रड"}


def english_number_words_to_digits(text: str) -> str:
    tokens = text.split()
    out: list[str] = []
    index = 0
    while index < len(tokens):
        word = tokens[index].strip(",.।")
        tail = tokens[index][len(word):] if tokens[index].startswith(word) else ""
        if word not in _DEVANAGARI_ENGLISH_UNITS and word not in _DEVANAGARI_ENGLISH_TENS and word not in _DEVANAGARI_HUNDRED:
            out.append(tokens[index])
            index += 1
            continue
        value, current, used = 0, 0, 0
        while index + used < len(tokens):
            w = tokens[index + used].strip(",.।")
            if w in _DEVANAGARI_ENGLISH_UNITS:
                current += _DEVANAGARI_ENGLISH_UNITS[w]
            elif w in _DEVANAGARI_ENGLISH_TENS:
                current += _DEVANAGARI_ENGLISH_TENS[w]
            elif w in _DEVANAGARI_HUNDRED:
                current = (current or 1) * 100
            else:
                break
            tail = tokens[index + used][len(w):] if tokens[index + used].startswith(w) else ""
            used += 1
        value = current
        out.append(f"{value}{tail}")
        index += used
    return " ".join(out)


def initial_greeting_text(language: str) -> str:
    return _text(
        "नमस्ते! मैं आपका मेडिसिन ऑर्डर असिस्टेंट हूँ। कृपया अपना नाम बताइए। या सीधे दवा बोलिए, जैसे डोलो 650 दो पत्ते।",
        "Hello, welcome to Medicure. Please tell me your name, or say the medicine, for example two strips of Dolo 650.",
        language,
    )


_PLURAL_EN = {"STRIP": "strips", "BOTTLE": "bottles", "BOX": "boxes",
              "TABLET": "tablets", "UNIT": "units"}


def _unit_label(unit: OrderUnit | str, language: str) -> str:
    value = OrderUnit(unit)
    if language == "hi":
        return UNIT_LABELS_HI[value]
    return value.value.title()


class VoiceService:
    def __init__(
        self,
        db: Session,
        *,
        stt: SpeechToText | None = None,
        tts: TextToSpeech | None = None,
        intent_parser: IntentParser | None = None,
        order_extractor=None,
        turn_reader=None,
    ):
        self.db = db
        self.settings = get_settings()
        self.orders = OrderService(db)
        self.voice_repository = VoiceRepository(db)
        self.order_repository = OrderRepository(db)
        self.medicine_repository = MedicineRepository(db)
        self.matching = MedicineMatchingService(db)
        self._stt = stt
        self._tts = tts
        self._intent_parser = intent_parser
        self._order_extractor = order_extractor
        self._turn_reader = turn_reader

    def _spoken_attributes(self, text: str) -> MedicineAttributes:
        return attributes_from_text(text, strengths=extract_strength_tokens(text))

    def _selection_strengths(
        self,
        text: str,
        candidates: list[MedicineMatchCandidate],
    ) -> set[str]:
        strengths = extract_strength_tokens(text) | spoken_hundreds(text)
        if candidates:
            shared = set.intersection(
                *(pack_size_tokens(candidate.description or "") for candidate in candidates)
            )
            strengths -= shared
        return strengths

    def _selection_attributes(
        self,
        text: str,
        candidates: list[MedicineMatchCandidate],
    ) -> MedicineAttributes:
        return attributes_from_text(
            text, strengths=self._selection_strengths(text, candidates)
        )

    def _has_ambiguous_strength_only(self, text: str) -> bool:
        strengths = extract_strength_tokens(text)
        if len(strengths) < 2:
            return False
        cleaned = text
        for strength in sorted(strengths, key=len, reverse=True):
            cleaned = re.sub(rf"(?<!\d){re.escape(strength)}(?!\d)", " ", cleaned)
        return len(quantity_values(cleaned)) <= 1

    def _not_found_draft(self, state: VoiceState, language: str) -> TurnDraft:
        state.pending = None
        state.summary_digest = None
        return TurnDraft(
            intent=VoiceIntent.ADD_ITEM,
            language=language,
            assistant_text=not_found_text(language),
        )

    @staticmethod
    def _skip_without_count(text: str) -> bool:
        """"जाइलो मैन नहीं चाहिए, उसे छोड़ दो, बाकी ऑर्डर रखो": a skip with no
        count is neither a list to split nor a new item to add."""
        return mentions_skip(text) and not re.search(r"\d", text) and extract_quantity_unit(text)[0] is None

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
        normalized = normalize_text(text)
        return re.search(
            r"(?:^|\s)(?:add|jo[dr]|ऐड|एड|जोड़\w*|डाल\w*)(?:\s|$)",  # "5 बोतल ऐड कर दो" (live call 2026-12-09)
            normalized,
            re.IGNORECASE,
        ) is not None

    def _log_matching(
        self,
        stage: str,
        text: str,
        candidates: list[MedicineMatchCandidate],
        selected: MedicineMatchCandidate | None,
        status: str,
    ) -> None:
        logger.info(
            "voice.medicine.match stage=%s status=%s text_len=%d strengths=%s candidate_ids=%s selected_id=%s",
            stage,
            status,
            len(text),
            ",".join(sorted(self._spoken_attributes(text).strengths)) or "-",
            ",".join(sorted(candidate.medicine_id for candidate in candidates)) or "-",
            selected.medicine_id if selected is not None else "-",
        )

    def create_session(
        self, payload: VoiceSessionCreate
    ) -> VoiceSessionRead:
        self._ensure_enabled()
        order_session = self.orders.create_session(
            OrderSessionCreate(
                customer_phone=payload.customer_phone,
                customer_name=payload.customer_name,
            )
        )
        order_db = self.order_repository.get_session(order_session.session_id)
        if order_db is None:
            raise VoiceError(500, "Order session could not be initialized.")

        now = utc_now()
        voice_expiry = now + timedelta(
            minutes=self.settings.voice_session_ttl_minutes
        )
        voice_session = VoiceSession(
            voice_session_id=f"voice_{uuid.uuid4().hex}",
            order_session=order_db,
            status=ACTIVE,
            language=payload.language,
            state_json=VoiceState(
                language=payload.language, initial_language=payload.language
            ).model_dump_json(),
            expires_at=min(_as_utc(order_session.expires_at), voice_expiry),
        )
        self.voice_repository.add_session(voice_session)
        self.db.commit()
        return self._serialize_session(voice_session)

    def get_session(self, public_voice_session_id: str) -> VoiceSessionRead:
        self._ensure_enabled()
        voice = self._get_voice(public_voice_session_id)
        if self._sync_status(voice):
            self.db.commit()
        return self._serialize_session(voice)

    def speech_language(self, public_voice_session_id: str) -> str:
        """Language for phone speech recognition: the one the call started in."""
        voice = self._get_voice(public_voice_session_id)
        state = self._load_state(voice)
        return state.initial_language or state.language

    def awaiting_confirmation(self, public_voice_session_id: str) -> bool:
        voice = self._get_voice(public_voice_session_id)
        state = self._load_state(voice)
        return (
            state.pending is None
            and not state.guard.pending_correction
            and state.summary_digest is not None
            and state.guard.can_confirm(state.summary_digest)
        )

    def process_text(
        self,
        public_voice_session_id: str,
        payload: VoiceTurnRequest,
    ) -> VoiceTurnResponse:
        self._ensure_enabled()
        voice = self._get_voice(
            public_voice_session_id, for_update=True
        )
        if self._sync_status(voice):
            self.db.commit()
        if voice.turn_count >= self.settings.voice_max_turns:
            raise VoiceError(
                429,
                "Voice session turn limit reached. Start a new session.",
            )

        # Sarvam writes Hindi speech in Devanagari: brand words and spelled
        # letters ("एम्लोडेक एटी") are read in the catalogue's Latin spelling.
        # Live call 2026-12-12: "1ला" (पहला) to a numbered question was not understood.
        payload = payload.model_copy(update={"text": _DIGIT_ORDINAL.sub(
            lambda m: _DIGIT_ORDINAL_WORDS[m.group(1)], payload.text)})
        latin = self.matching.latinize(payload.text)
        if latin != payload.text:
            payload = payload.model_copy(update={"text": latin})
        state = self._load_state(voice)
        language = payload.language or detect_language(
            payload.text, state.language
        )
        state.language = language
        voice.language = language
        parsed = None
        if voice.status != ACTIVE:
            if voice.status != CONFIRMED:
                raise VoiceError(
                    409,
                    f"Voice session is not active ({voice.status}).",
                )
            parsed = self._parse_intent(
                payload.text, language, state.pending
            )
            if self._TENTATIVE_CONFIRM.search(payload.text) or self._CLEAR_CONFIRM.search(payload.text):
                # "हाँ कन्फर्म कर दूँगा" after the order is placed: already confirmed.
                parsed = parsed.model_copy(update={"intent": VoiceIntent.CONFIRM_ORDER})
            if parsed.intent not in {
                VoiceIntent.CONFIRM_ORDER,
                VoiceIntent.SHOW_SUMMARY,
                VoiceIntent.END_CALL,
                VoiceIntent.HELP,
            }:
                raise VoiceError(
                    409,
                    "Voice session is not active (CONFIRMED).",
                )
        requests_before = len(state.requests)
        cart_before = {i.medicine_id for i in voice.order_session.items}
        self._turn_text = payload.text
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
        draft = self._read_back_when_asked(voice, state, draft, language)
        if voice.status == ACTIVE:
            draft = self._ask_brand_check(state, draft, language)
        self._track_unresolved(state, payload.text, draft, language)
        # The no-outcome check only for a turn that changed nothing at all; a
        # list's items were each checked as they were handled.
        untouched = len(state.requests) == requests_before and cart_before == {
            i.medicine_id for i in voice.order_session.items}
        self._ledger_update(voice, state, payload.text, draft if untouched else None)
        draft = self._shorten_repeat(state, draft, language)
        # One line per turn: where an item is in the pipeline. No phone, no name.
        logger.info(
            "voice.turn.state session=%s turn=%s intent=%s cart_items=%s pending=%s queued=%s "
            "deferred=%s unresolved=%s",
            voice.voice_session_id[-8:], voice.turn_count + 1, draft.intent.value,
            len(voice.order_session.items), state.pending.kind if state.pending else "-",
            len(state.queued), len(state.deferred), len(state.unresolved),
        )
        voice.turn_count += 1
        voice.last_intent = draft.intent.value
        voice.state_json = state.model_dump_json()
        self.db.commit()

        tts_audio, tts_error = self._maybe_synthesize(
            draft.assistant_text, draft.language, payload.speak
        )
        return self._turn_response(
            voice, draft, tts_audio=tts_audio, tts_error=tts_error
        )

    def process_audio(
        self,
        public_voice_session_id: str,
        audio_bytes: bytes,
        *,
        filename: str | None,
        content_type: str | None,
        language: str | None = None,
        speak: bool = True,
    ) -> VoiceTurnResponse:
        self._ensure_enabled()
        self._validate_audio(audio_bytes, content_type)
        voice = self._get_voice(public_voice_session_id)
        if self._sync_status(voice):
            self.db.commit()
        self._require_active(voice)

        # Prefer the session language over auto-detection: short Hindi clips are
        # often misdetected as English, which can trigger slow repetition loops.
        transcription_language = (
            language
            if language in {"hi", "en"}
            else (voice.language if voice.language in {"hi", "en"} else None)
        )
        transcription = self._get_stt().transcribe(
            audio_bytes,
            filename=filename,
            language=transcription_language,
        )
        if len(transcription.transcript) > self.settings.voice_max_transcript_chars:
            raise VoiceError(
                400,
                "The spoken request is too long. Please keep it under "
                f"{self.settings.voice_max_transcript_chars} characters.",
            )
        turn = self.process_text(
            public_voice_session_id,
            VoiceTurnRequest(
                text=transcription.transcript,
                language=(
                    transcription.language
                    if transcription.language in {"hi", "en"}
                    else None
                ),
                speak=speak,
            ),
        )
        return turn.model_copy(
            update={"transcript": transcription.transcript}
        )

    def transcribe_audio(
        self,
        audio_bytes: bytes,
        *,
        filename: str | None,
        content_type: str | None,
        language: str | None = None,
        allow_fallback: bool = True,
    ) -> VoiceTranscriptRead:
        self._ensure_enabled()
        self._validate_audio(audio_bytes, content_type)
        extra = {} if allow_fallback else {"allow_fallback": False}
        result = self._get_stt().transcribe(
            audio_bytes,
            filename=filename,
            language=language if language in {"hi", "en"} else None,
            **extra,
        )
        if len(result.transcript) > self.settings.voice_max_transcript_chars:
            raise VoiceError(
                400,
                "The transcription is too long to process.",
            )
        return VoiceTranscriptRead(
            transcript=result.transcript,
            language=result.language,
            language_probability=result.language_probability,
            duration_seconds=result.duration_seconds,
        )

    def end_session(self, public_voice_session_id: str) -> VoiceSessionRead:
        self._ensure_enabled()
        voice = self._get_voice(
            public_voice_session_id, for_update=True
        )
        if self._sync_status(voice):
            self.db.commit()
        state = self._load_state(voice)
        state.pending = None
        state.summary_digest = None
        voice.ended_at = voice.ended_at or utc_now()

        if voice.status == ACTIVE:
            try:
                self.orders.cancel_session(
                    voice.order_session.session_id
                )
                voice.status = ENDED
            except OrderError:
                refreshed = self.orders.get_session(
                    voice.order_session.session_id
                )
                if refreshed.status == SessionStatus.CONFIRMED:
                    voice.status = CONFIRMED
                elif refreshed.status == SessionStatus.CANCELLED:
                    voice.status = CANCELLED
                elif refreshed.status == SessionStatus.EXPIRED:
                    voice.status = EXPIRED
                else:
                    voice.status = ENDED

        voice.state_json = state.model_dump_json()
        self.db.commit()
        return self._serialize_session(voice)

    def status(self) -> VoiceStatusRead:
        stt_ready = (
            importlib.util.find_spec("faster_whisper") is not None
        )
        tts_ready = (
            self.settings.voice_tts_enabled
            and importlib.util.find_spec("kokoro_onnx") is not None
            and self._tts_files_available()
        )
        llm_ready = (
            self.settings.voice_llm_enabled
            and importlib.util.find_spec("httpx") is not None
        )
        return VoiceStatusRead(
            enabled=self.settings.voice_enabled,
            stt=VoiceComponentRead(
                provider=(
                    "sarvam"
                    if self.settings.voice_stt_provider == "sarvam" and self.settings.sarvam_api_key
                    else "faster-whisper"
                ),
                ready=stt_ready,
                detail=(
                    (f"Sarvam {self.settings.sarvam_stt_model}"
                     + (f" ({self.settings.sarvam_stt_mode})" if self.settings.sarvam_stt_model.startswith("saaras") else "")
                     + f"; backup Whisper {self.settings.voice_stt_model} on {self.settings.voice_stt_device}.")
                    if self.settings.voice_stt_provider == "sarvam" and self.settings.sarvam_api_key
                    else f"Model {self.settings.voice_stt_model} on {self.settings.voice_stt_device}."
                ),
            ),
            tts=VoiceComponentRead(
                provider="kokoro-onnx",
                ready=tts_ready,
                detail=(
                    "Local Kokoro-82M speech synthesis is configured."
                    if tts_ready
                    else "Kokoro model files or package are unavailable."
                ),
            ),
            llm=VoiceComponentRead(
                provider="ollama",
                ready=llm_ready,
                detail=(
                    f"Intent extraction uses {self.settings.ollama_model}."
                    if self.settings.voice_llm_enabled
                    else "Optional Ollama intent extraction is disabled."
                ),
            ),
        )

    # Only these end a spoken list early; anything else (an item not found,
    # an unclear part) is reported and the next item still follows.
    _LIST_STOPPING_INTENTS = frozenset({
        VoiceIntent.CONFIRM_ORDER, VoiceIntent.CANCEL_ORDER, VoiceIntent.END_CALL,
        VoiceIntent.SHOW_SUMMARY, VoiceIntent.UPDATE_ITEM, VoiceIntent.REMOVE_ITEM,
    })

    _LIST_SEPARATOR = re.compile(
        r"\s*[,।]\s*|(?<!\S)(?:and|aur|or|और|तथा|फिर|phir|साथ में|saath mein)(?!\S)",
        re.IGNORECASE,
    )

    def _split_medicines(self, text: str) -> list[str] | None:
        """ "कॉम्बिफ्लेम दो पत्ते और डिस्प्रिन एक पत्ता" -> one part per medicine.

        Only when every part names a different catalogue medicine; "BRUFEN
        400 और दो स्ट्रिप" stays one request.
        """
        # Live Exotel call 13:38: "सीरम 500 के 5 पत्ते टोलो 650 के 4 पत्ते
        # ब्रोफिन 200 के 5 पत्ते ऐड कर दो" had no commas. Recording 2026-12-07:
        # "...सोरबिलाइन के तीन डेक्सोरेंज सिरप दो क्रेमाफिन प्लस की तीन बोतल..."
        # also ends items with "के तीन" and "सिरप दो". Each count ends an item.
        if is_strong_correction(text) or self._skip_without_count(text) or self._CONTINUE_ORDER.search(text):
            # "डोलो 650 की चार की जगह सात पत्ते" is one correction; "हाँ और
            # दवा चाहिए ..." is split after that phrase is taken off.
            return None
        if self._count_first(text):
            # "दो स्ट्रिप डोलो 650, तीन स्ट्रिप पैंटोसिड, एक बोतल बिकोसूल": the
            # count comes before its name, so an item starts at each count.
            # Ending items after the count gave PANTOCID the "एक बोतल" of the
            # next medicine.
            marked = self._COUNT_UNIT_START.sub(",", text)
        else:
            marked = self._ITEM_END.sub(lambda m: m.group(0) + ",", text)
        if not self._LIST_SEPARATOR.search(marked):
            return None
        parts = [p.strip(" ,.।") for p in self._LIST_SEPARATOR.split(marked)]
        parts = [self._mark_strengths(p) for p in parts if p]
        # "..., ओके कंप्लीट" / "..., ऐड कर दो" / ", चाहिए": not an item.
        while len(parts) > 1 and self._is_list_filler(parts[-1]):
            parts.pop()
        while len(parts) > 1 and self._is_list_filler(parts[0]):
            parts.pop(0)
        if len(parts) > 2 and self._NAME_MARKER.search(parts[0]) and extract_quantity_unit(parts[0])[0] is None:
            parts.pop(0)  # "मेरा नाम हर्ष है, मुझे ... चाहिए": the name is taken separately
        parts = self._merge_list_fragments(parts)
        if len(parts) < 2:
            return None
        quantities = [extract_quantity_unit(part) for part in parts]
        named = [
            {normalize_text(c.medicine_name) for c in self.matching.suggestions_from_utterance(part)}
            for part in parts
        ]
        if any(quantity is not None for quantity, _, _ in quantities):
            # The client's sample call: "वेलेंटास 100 के 20 पत्ते, वेलेंटास
            # 200 के 20 पत्ते, नेबी स्टार 5 के 50 पत्ते, ...". Each item is
            # taken in turn: one not in the list is said so, one without a
            # count is asked, and the rest of the list still follows.
            return parts
        if not all(named) or len(set().union(*named)) < sum(len(n) for n in named):
            return None
        # Only a comma between names ("brufin, dolo650") is how Whisper echoed
        # its hint list on live calls: ask which one instead.
        joined_by_word = bool(re.search(r"(?<!\S)(?:and|aur|or|और|तथा|फिर|phir|साथ में|saath mein)(?!\S)", text, re.IGNORECASE))
        return parts if joined_by_word else None

    _COUNT_WORD = r"(?:एक|दो|तीन|चार|पांच|पाँच|छह|सात|आठ|नौ|दस|ek|do|teen|char|paanch|one|two|three|four|five)"
    _PACK_WORD = (
        r"(?:पत्ते|पत्ता|पत्ती|पट्टे|स्ट्रिप|strips?|बोतल|बोतलें|बॉटल|bottles?|डिब्बे|डिब्बा|गोली|गोलियां|tablets?)"
    )
    # Where one item of a spoken list ends, when more words follow:
    # "के दो पत्ते" / "5 पत्ते", "की तीन" (no unit) and "सिरप दो" / "बोतल तीन"
    # (unit first). Bare digits after के or a unit are strengths ("के 10",
    # "सिरप 250"), never an item end.
    _ITEM_END = re.compile(
        rf"(?<!\S)(?:(?:\d+|{_COUNT_WORD})\s+{_PACK_WORD}(?!\s+{_COUNT_WORD}(?!\S))"
        rf"|(?:के|की|ke|ki)\s+{_COUNT_WORD}(?!\s+(?:{_PACK_WORD}|\d))"
        rf"|(?:{_PACK_WORD}|सिरप|syrup)\s+{_COUNT_WORD}(?!\s+(?:{_PACK_WORD}|\d)))(?=\s+\S)",
        re.IGNORECASE,
    )
    _COUNT_UNIT_START = re.compile(rf"(?<!\S)(?=(?:\d+|{_COUNT_WORD})\s+{_PACK_WORD}(?!\S))", re.IGNORECASE)
    _LEAD_IN_WORDS = frozenset(normalize_text(word) for word in (
        "मुझे", "हमें", "मेरे", "को", "लिए", "please", "प्लीज़", "प्लीज", "जी", "हाँ", "हां", "ok", "ओके", "और",
        "भैया", "भाई", "sir", "सर", "मैडम", "madam", "ये", "यह", "भेज", "दो", "दीजिए", "चाहिए", "i", "want", "need",
    ))

    def _count_first(self, text: str) -> bool:
        """True when the list begins with count + unit before any name:
        "मुझे दो पत्ते डोलो 650 और तीन पत्ते डाइजीन"."""
        match = self._COUNT_UNIT_START.search(text)
        if match is None:
            return False
        before = [w for w in normalize_text(text[:match.start()]).split() if w not in self._LEAD_IN_WORDS]
        return not before and bool(re.search(rf"(?:{self._PACK_WORD})\s+[^\s,।]+", text[match.start():], re.IGNORECASE))

    _LIST_FILLER_WORDS = frozenset(normalize_text(word) for word in (
        "ओके", "ओक", "ok", "okay", "कंप्लीट", "कम्प्लीट", "complete", "completed", "बस", "इतना", "इतनी", "ही",
        "ऐड", "add", "कर", "दो", "दीजिए", "दे", "देना", "चाहिए", "चाहिये", "जी", "हाँ", "हां", "thank", "you",
        "थैंक", "यू", "धन्यवाद", "सब", "भी", "please", "प्लीज़", "प्लीज", "done", "that's", "all", "it",
        # Client call 2026-12-08: "अभी और ऐड करना है, ब्रोफेन 200 के 5 पत्ते".
        "अभी", "और", "करना", "करनी", "है", "हैं", "मुझे", "दवा", "दवाई", "दवाइयाँ",
    ))

    def _merge_list_fragments(self, parts: list[str]) -> list[str]:
        """A part is an item when it names something and has a count, a
        catalogue name or a count word ("सोरबिलाइन तीन"). Anything else
        belongs to its neighbour: "BRUFEN 400 और दो स्ट्रिप" (a count with no
        name), "ब्रूफेन दो पत्ते 400 वाला" (a strength said after the count)."""
        items: list[str] = []
        open_name = False  # the last item names a listed medicine but has no count yet
        last_counted = False  # the last item already has its own count
        carry = ""
        carry_counted = False
        carry_named = False  # the carry has name words of its own
        for part in parts:
            quantity, _, remaining = extract_quantity_unit(part)
            words = re.sub(rf"(?<!\S){self._COUNT_WORD}(?!\S)", " ", clean_medicine_query(remaining),
                           flags=re.IGNORECASE)
            listed = bool(self.matching.suggestions_from_utterance(part))
            counted = quantity is not None or bool(
                re.search(rf"(?<!\S){self._COUNT_WORD}(?!\S)", part, re.IGNORECASE)
                # Saaras v4 writes the count as a digit: "सरफासिन 3".
                or re.search(r"(?<![\d.])[1-9]\d?\s*[।.]?\s*$", part))
            is_item = bool(words.strip()) and (counted or listed)
            if is_item and not listed and open_name:
                # "मुझे ब्रूफेन, 200, MG के 4 पत्ते": the count after a listed
                # name with none of its own is that medicine's count.
                is_item = False
            if is_item:
                if carry and ((carry_counted and counted) or carry_named):
                    # Saaras v4: "दो, 650 के दो पत्ते, सरफासिन तीन": the nameless
                    # "650 के दो पत्ते" is its own item (asked about), never glued
                    # to the next one, which was then lost. Likewise a misheard
                    # name ("टोलो 650 के ढाई पे आधी, ब्रूफेन 200 के तीन पत्ते"):
                    # glued on, its numbers changed the BRUFEN item.
                    items.append(carry)
                    carry = ""
                items.append(f"{carry} {part}".strip())
                carry = ""
                carry_counted = False
                carry_named = False
                open_name = listed and not counted
                last_counted = counted
            elif items and last_counted and self._has_name_words(words) and not re.search(
                    r"(?<!\S)(?:वाला|वाली|वाले|wala|wali|wale)(?!\S)", part, re.IGNORECASE):
                # Live call 2026-12-11: "ए पी ड्रॉप 5 डब्बे, आर्सीटोल नैनो शुगर
                # फ्री": the second medicine has no count of its own. Glued to
                # the first it took APDROP's "5 डब्बे" and APDROP was lost.
                # A name after an item that has its count is a new item; its
                # count is asked, never borrowed.
                items.append(part)
                open_name = False
                last_counted = False
            elif items:
                items[-1] = f"{items[-1]} {part}"
                open_name = open_name and not counted
                last_counted = last_counted or counted
            else:
                carry = f"{carry} {part}".strip()
                carry_counted = carry_counted or counted
                carry_named = carry_named or bool(words.strip())
        if carry:
            if not items:
                return [carry]
            items[-1] = f"{items[-1]} {carry}"
        logger.info("voice.list.segments heard_parts=%s items=%s", len(parts), len(items))
        return items

    _NOT_NAME_WORDS = frozenset(normalize_text(word) for word in (
        "वाला", "वाली", "वाले", "wala", "wali", "wale", "mg", "ml", "gm", "एमजी", "एमएल", "ग्राम", "टैब", "tab",
        "tablet", "टैबलेट", "सिरप", "syrup", "कैप्सूल", "capsule", "क्रीम", "cream", "ड्रॉप", "drop", "लोशन",
        "lotion", "ऑयल", "oil", "strength", "स्ट्रेंथ", "इंजेक्शन", "injection", "inj", "आयल", "बाम", "balm",
        "सस्पेंशन", "suspension", "गोली", "बॉक्स", "box",
    ))

    def _has_name_words(self, words: str) -> bool:
        """Words that could be a medicine name ("आर्सीटोल नैनो"), not only a
        strength, form or filler ("400 वाला", "टैब", "ऐड कर दो")."""
        return any(
            sum(not unicodedata.category(ch).startswith("M") for ch in w) >= 4
            and not any(ch.isdigit() for ch in w)
            and w not in self._LIST_FILLER_WORDS and w not in self._LEAD_IN_WORDS and w not in self._NOT_NAME_WORDS
            for w in normalize_text(words).split())

    def _is_list_filler(self, part: str) -> bool:
        """"ओके कंप्लीट" / "ऐड कर दो" at the end of a list is not a medicine."""
        if is_nothing_more(part):
            return True
        words = normalize_text(part).split()
        return bool(words) and all(word in self._LIST_FILLER_WORDS for word in words)
    _GLUED_DO_PATTE = re.compile(r"(?<!\S)(?:दुपत्ते|दुपत्ता|दोपत्ते|dupatte|dupatta|dopatte)(?!\S)", re.IGNORECASE)
    _UNIT_AFTER = (r"\s*(?:के\s+|ke\s+)?(?:पत्ते|पत्ता|पत्ती|पट्टे|पट्टी|स्ट्रिप्स|स्ट्रिप|strips?|patte|patta|बोतलें|बोतल|"
                   r"बॉटल|bottles?|गोलियां|गोली|goli|tablets?|डिब्बे|डिब्बा|डब्बे|डब्बा|बॉक्स|box(?:es)?)(?!\w)")

    _HINDI_DIGIT = {"एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "छे": 6, "छः": 6,
                    "छ": 6, "सात": 7, "आठ": 8, "नौ": 9}
    _SPOKEN_HUNDREDS = re.compile(
        r"(?<!\S)(?:(?P<half>डेढ़|ढाई)|(?P<mod>साढ़े|सवा|पौने)\s+(?P<base>\S+))\s+सौ(?!\S)"
    )

    def _spoken_hundreds_to_digits(self, text: str) -> str:
        """Sarvam writes strengths as words (live recording 2026-12-07):
        "साढ़े छे सौ" = 650, "डेढ़ सौ" = 150, "ढाई सौ" = 250 ("छह सौ पचास"
        is left to split_spoken_hundreds).
        A value over 100 is never an order count, so this only gives the
        strength its digits; "साढ़े छे" alone is not touched."""
        def value(match):
            if match.group("half"):
                return {"डेढ़": "150", "ढाई": "250"}[match.group("half")]
            if match.group("mod"):
                base = self._HINDI_DIGIT.get(match.group("base"))
                if base is None:
                    return match.group(0)
                return str(base * 100 + {"साढ़े": 50, "सवा": 25, "पौने": -25}[match.group("mod")])
        return self._SPOKEN_HUNDREDS.sub(value, text)

    _DASHED = re.compile(r"(?<![\d.])(\d+)\s*-\s*(\d+)(?=\s+\S)")

    def _strength_dash_count(self, text: str) -> str:
        """"atorva 10-5 पत्ते" is ATORVA-10, 5 strips (live call 2026-12-11: it
        was read as two counts and ATORVA 10 was "not in our list"). Only when
        the words before it plus the first number name exactly one listed
        product and a unit follows; "5-6 पत्ते" (a range) is left alone.
        """
        match = self._DASHED.search(text)
        if match is None:
            return text
        before = text[:match.start()].strip()
        after = text[match.end():]
        if not before or extract_quantity_unit(f"{match.group(2)}{after}")[1] is None:
            return text
        found = self.matching.search(f"{clean_medicine_query(before)} {match.group(1)}")
        if found.status not in ("EXACT_MATCH", "STRICT_MATCH") or len(found.candidates) != 1:
            return text
        if match.group(1) not in attributes_from_candidate(found.candidates[0]).strengths \
                and match.group(1) not in normalize_text(found.candidates[0].medicine_name).replace("-", " ").split():
            return text
        return f"{text[:match.start()]}{match.group(1)} के {match.group(2)}{after}"

    def _number_before_brand(self, text: str) -> str:
        """"590 atorfit 10, 5 पत्ते": a number said just before the brand is
        neither its strength nor its count when the item has its own count
        with a unit. It is left out (logged); it once became the strength
        "10/590" and ATORFIT 10 was refused (live call 2026-12-11).
        """
        match = re.match(r"^((?:\S+\s+)*?)(\d+)\s+(?=\S)", text)
        if match is None:
            return text
        before, number, rest = match.group(1), match.group(2), text[match.end():]
        if before and any(w not in self._LEAD_IN_WORDS for w in normalize_text(before).split()):
            return text
        first = normalize_text(rest).split()[:1]
        if not first or not any(k.split()[0] == first[0] for k in self.matching.brands_in_utterance(rest)):
            return text
        count, unit, _ = extract_quantity_unit(rest)
        if count is None or unit is None:
            return text  # "2 brufen 400": the number may be the count
        logger.info("voice.heard.number_dropped number=%s", number)
        return f"{before}{rest}"

    def _one_brand_strength(self, value: str) -> bool:
        owners = {brand_key(c.medicine_name) for c in self._strength_candidates(value)}
        return len(owners) == 1

    def _normalize_heard(self, text: str) -> str:
        """Sarvam's ways of writing a phone order, put the way the parser expects.

        - "कॉम्बी फ्लेम" / "Livo Set": a name split in two is joined back when
          only the joined form is a catalogue name or alias.
        - "दुपत्ते": दो पत्ते said fast.
        - "ब्रूफेन 201 पत्ता": "200 एक पत्ता" written as one number.
        - "कैलपोल सिरप 250 एक बोतल": 250 is the listed strength, not a count.
        """
        text = self._GLUED_DO_PATTE.sub("दो पत्ते", text)
        # Live call 2026-12-10: "डोलो 650 5 पत्ते" was written "22650 5 पत्ते".
        text = re.sub(r"(?<![\d.])22\s?650(?![\d.])", "डोलो 650", text)
        # Live call 2026-12-12 (call 72): "20650 के 2 पत्ते". A 4-5 digit number
        # whose last three digits are a strength only one brand has is that
        # strength with sounds glued in front; the strength alone is offered
        # as a yes/no (never added unasked).
        text = re.sub(r"(?<![\d.])\d{1,2}(\d{3})(?![\d.])(?=\s+(?:के|की|का)(?!\S))",
                      lambda m: m.group(1) if self._one_brand_strength(m.group(1)) else m.group(0), text)
        text = self._number_before_brand(text)
        text = self._strength_dash_count(text)
        text = self._spoken_hundreds_to_digits(text)
        text = english_number_words_to_digits(text)
        tokens = text.split()
        if len(tokens) >= 2:
            lexicon = set(self.matching._aliases()) | {
                normalize_text(m.medicine_name) for m in self.matching.repository.list_all_active()
            }
            joined_tokens = []
            index = 0
            while index < len(tokens):
                if index + 1 < len(tokens):
                    left = normalize_text(tokens[index])
                    right = normalize_text(tokens[index + 1])
                    glued = normalize_text(tokens[index] + tokens[index + 1])
                    if glued in lexicon and left not in lexicon and right not in lexicon:
                        joined_tokens.append(tokens[index] + tokens[index + 1])
                        index += 2
                        continue
                joined_tokens.append(tokens[index])
                index += 1
            text = " ".join(joined_tokens)
        strengths = self._catalogue_strengths()
        if not strengths:
            return text

        def split_number(match):
            number = match.group(1)
            if number in strengths:
                return match.group(0)
            value = int(number)
            for strength in sorted(strengths, key=len, reverse=True):
                rest = None
                if int(strength) >= 100 and 0 < value - int(strength) <= 9:
                    rest = str(value - int(strength))  # 201 = 200 + 1
                elif (
                    number.startswith(strength)
                    and len(number) - len(strength) == 1
                    and number[len(strength):] != "0"
                ):
                    rest = number[len(strength):]  # 6502 = 650 + 2
                if rest is not None:
                    return f"{strength} {rest}"
            return match.group(0)

        text = re.sub(rf"(?<!\d)(\d{{3,4}})(?={self._UNIT_AFTER})", split_number, text)
        return self._mark_strengths(text, strengths)

    def _mark_strengths(self, text: str, strengths: set[str] | None = None) -> str:
        """"कैलपोल सिरप 250 एक बोतल" / "वेलेंटास 100 के 20 पत्ते": two numbers
        in one request; the listed strength gets "mg" so it is not a count.
        The number right before पत्ते/बोतल is always the count. Lists are
        marked one item at a time."""
        if self._LIST_SEPARATOR.search(text) or not has_ambiguous_quantity(text):
            return text
        strengths = self._catalogue_strengths() if strengths is None else strengths
        for strength in sorted(strengths, key=len, reverse=True):
            if int(strength) >= 20:
                text = re.sub(
                    rf"(?<![\d.]){strength}(?!\d|\s*(?:mg|ml|एमजी|एमएल)(?!\w)|{self._UNIT_AFTER})",
                    f"{strength}mg", text, count=1, flags=re.IGNORECASE,
                )
        return text

    def _catalogue_strengths(self) -> set[str]:
        values = set()
        for medicine in self.matching.repository.list_all_active():
            candidate = MedicineMatchCandidate(
                medicine_id=medicine.medicine_id,
                medicine_name=medicine.medicine_name,
                description=medicine.description,
                match_type="EXACT_NAME",
            )
            values |= {v for v in attributes_from_candidate(candidate).strengths if v.isdigit()}
        return values

    _NAME_MARKER = re.compile(r"(?<!\S)(?:नाम|naam|name)(?!\S)", re.IGNORECASE)

    def _explicit_name(self, voice, state, text: str, language: str) -> TurnDraft | None:
        """"मेरा नाम नितिन प्रजापति है" at any point: save (or correct) the name."""
        if voice.status != ACTIVE or not self._NAME_MARKER.search(text):
            return None
        if self.matching.suggestions_from_utterance(text):
            return None
        name = extract_caller_name(text)
        if name is None:
            return None
        voice.order_session.customer_name = name[:255]
        state.name_asks = 2
        logger.info("voice.customer_name.saved chars=%s explicit=1", len(name))
        if state.pending is not None:
            follow = self._pending_question(state.pending, language)
        elif voice.order_session.items:
            follow = _text(_COLLECT_NEXT_HI, _COLLECT_NEXT_EN, language)
        else:
            follow = _text("कौन सी दवा चाहिए, और कितनी? जैसे डोलो 650 दो पत्ते।", "Which medicine do you want, and how many?", language)
        return TurnDraft(
            intent=VoiceIntent.UNKNOWN,
            language=language,
            assistant_text=_text(f"धन्यवाद {name} जी। ", f"Thank you, {name}. ", language) + follow,
        )

    @staticmethod
    def _unclear_name_draft(language: str) -> TurnDraft:
        return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language, assistant_text=_text(
            "माफ़ कीजिए, दवा का नाम साफ़ सुनाई नहीं दिया। कृपया दवा का नाम दोबारा बताइए।",
            "Sorry, I did not catch the medicine name. Please say it again.", language))

    _CONTINUE_ORDER = re.compile(
        r"(?:और|aur)\s+(?:भी\s+|और\s+|कोई\s+|koi\s+)*(?:दवा|दवाई|दवाइयां|दवाइयाँ|दवाएं|मेडिसिन|medicine|medicines|dawa|dawai)"
        r"|(?:और|aur)\s+(?:कुछ\s+|kuch\s+|भी\s+)*(?:चाहिए|chahiye)|more medicines?|something else",
        re.IGNORECASE,
    )
    _TENTATIVE_CONFIRM = re.compile(
        r"(?:कन्फर्म|कंफर्म|confirm)\S*\s+(?:\S+\s+)?(?:कर\s+)?(?:दूं|दूँ|दू|दूंगा|दूँगा|दूंगी|करूं|करूँ|करू|करूंगा|करूँगा|करेंगे|karu|karun|dun|doon|dunga)(?![^\s।.,!?])"
        r"|(?:कन्फर्म|कंफर्म|confirm)[^?]*\?",
        re.IGNORECASE,
    )

    # "कन्फर्म कर दो" / "confirm karo": a clear go-ahead, even beside a "करूँ".
    _CLEAR_CONFIRM = re.compile(
        r"(?:कन्फर्म|कंफर्म|confirm)\S*\s+(?:कर\s+)?(?:दो|दीजिए|दीजिये|करो|करें|करिए|karo|kar\s+do|kardo)(?![^\s।.,!?])",
        re.IGNORECASE,
    )

    def _pending_question(self, pending, language: str) -> str:
        if pending.kind == "candidate":
            return self._candidate_retry_prompt(pending, language)
        candidate = MedicineMatchCandidate(
            medicine_id=pending.medicine_id,
            medicine_name=pending.medicine_name or "",
            description=pending.description or "",
            match_type="EXACT_NAME",
        )
        return self._quantity_prompt(candidate, pending.quantity, pending.unit, language)

    _NAMED_NOT_FOUND = re.compile(r"((?:[^।.?]|(?<=\d)\.(?=\d))+?) (?:हमारी लिस्ट में नहीं मिली|is not in our list)")

    def _heard_name(self, part: str, language: str) -> str:
        query = (self._parse_intent(part, language, None).medicine_query or "").strip()
        query = " ".join(re.sub(rf"(?<!\S){self._COUNT_WORD}(?!\S)", " ", query, flags=re.IGNORECASE).split())
        return query.upper() if query.isascii() else query

    def _remember_unresolved(self, state, names) -> None:
        for name in names:
            if name and name not in state.unresolved:
                state.unresolved = (state.unresolved + [name])[-20:]

    def _abandon_queue(self, state, language: str, *, deferred: bool = False) -> None:
        """Items of a spoken list that will not be asked about any more are
        never dropped silently: the read-back names them as not added."""
        names = [self._heard_name(part, language) for part in state.queued]
        names += [self._open_name(o) for o in state.open]
        state.open = []
        if deferred:
            names += [d.medicine_name or "" for d in state.deferred]
            state.deferred = []
        if any(names):
            logger.info("voice.queue.abandoned count=%s", len([n for n in names if n]))
        self._remember_unresolved(state, names)
        state.queued = []

    _NOT_A_NAME = frozenset(normalize_text(w) for w in (
        "एम", "एल", "एमएल", "ml", "mg", "एमजी", "सिरप", "syrup", "बोतल", "पत्ते", "पत्ता", "स्ट्रिप", "strip",
        "टैबलेट", "tablet", "दें", "दो", "दे", "दीजिए", "कर", "है", "हैं", "मुझे", "पैक", "ऐड", "add", "जोड़",
        "की", "के", "का", "तो", "भी", "और", "वाली", "वाला", "ये", "यह", "हूँ", "हूं", "hoon", "hun", "hmm", "o",
        "ओ", "हम्म", "अच्छा", "ठीक",
    ))

    def _has_name_word(self, name: str) -> bool:
        return any(not w.isdigit() and w not in self._NOT_A_NAME and extract_quantity(w) is None
                   for w in normalize_text(name).split())

    _OPEN_STATUSES = ("ASKING", "WAITING")

    def _question_options(self, question) -> list[str]:
        if question is None:
            return []
        if question.candidates:
            return [c.medicine_id for c in question.candidates]
        return [question.medicine_id] if question.medicine_id else []

    def _ledger_update(self, voice, state, spoken: str, draft: TurnDraft | None = None, *, part: bool = False) -> None:
        """Bring the request ledger up to date with the cart and the questions.

        Called after each item of a spoken list and after every turn. A cart
        line is credited to the open request it answers, else it is a new
        request. A question is matched to its request by the offered IDs.
        """
        requests = state.requests
        cart = {i.medicine_id: i for i in voice.order_session.items}
        claimed = {r.medicine_id for r in requests if r.status == "ADDED"}

        def new(status, options, spoken_text, **extra):
            request = OrderRequest(id=f"R{len(requests) + 1}", spoken=spoken_text[:120], status=status,
                                   options=options, **extra)
            requests.append(request)
            logger.info("voice.request.new id=%s status=%s options=%s", request.id, status, ",".join(options))
            return request

        changed = False
        # 1. Removed lines.
        for r in requests:
            if r.status == "ADDED" and r.medicine_id not in cart:
                r.status = "SKIPPED"
                claimed.discard(r.medicine_id)
        # 2. New lines: credit the request that asked about them.
        for medicine_id, item in cart.items():
            if medicine_id in claimed:
                r = next(r for r in requests if r.status == "ADDED" and r.medicine_id == medicine_id)
                r.quantity, r.unit = item.quantity, str(getattr(item.unit, "value", item.unit))
                continue
            owner = None
            if not (part and self._has_name_words(clean_medicine_query(extract_quantity_unit(spoken)[2]))):
                # Answers ("हाँ", "5", "पहली वाली") close an open request; a list
                # item that names its own medicine is its own request.
                owner = next((r for r in requests if r.status in self._OPEN_STATUSES and medicine_id in r.options), None)
            owner = owner or next((r for r in requests if r.status in ("SKIPPED", "UNAVAILABLE")
                                   and medicine_id in r.options), None)
            fields = dict(medicine_id=medicine_id, medicine_name=self._option_name(medicine_id), quantity=item.quantity,
                          unit=str(getattr(item.unit, "value", item.unit)))
            if owner is not None:
                owner.status = "ADDED"
                owner.__dict__.update(fields)
            else:
                new("ADDED", [medicine_id], spoken, **fields)
            claimed.add(medicine_id)
            changed = True
        # 3. Questions: the current one is ASKING, parked ones WAITING.
        asking = self._question_options(state.pending)
        waiting = [self._question_options(q) for q in list(state.open) + list(state.deferred)]
        for options, status in [(asking, "ASKING")] + [(w, "WAITING") for w in waiting]:
            if not options or set(options) <= claimed:
                continue
            owner = next((r for r in requests if r.status != "ADDED" and set(r.options) & set(options)
                          and (r.status in self._OPEN_STATUSES or set(r.options) == set(options))), None)
            if owner is None:
                new(status, options, spoken)
                changed = True
            elif owner.status != status:
                owner.status, owner.options = status, options
        # 4. A question that ended without a line: skipped.
        live = set(asking).union(*map(set, waiting)) if waiting else set(asking)
        declined = bool(spoken) and (is_skip_request(spoken) or is_plain_negative(spoken)
                                     or bool(re.search(r"(?<!\S)(?:नहीं|नही|no|nahi)\s+चाहिए(?!\S)", spoken)))
        for r in requests:
            if r.status in self._OPEN_STATUSES and not set(r.options) & live:
                r.status = "SKIPPED"
                r.declined = declined
                logger.info("voice.request.skipped id=%s declined=%s", r.id, declined)
        # 5. Named as not found / not understood.
        known = {normalize_text(r.spoken) for r in requests} | {
            normalize_text(self._option_name(o) or "") for r in requests if r.status != "ADDED" for o in r.options[:1]}
        known.discard("")
        for name in state.unresolved:
            key = normalize_text(name)
            if not any(key == k or key in k or (len(k) >= 4 and k in key) for k in known):
                new("UNAVAILABLE", [], name)
                known.add(normalize_text(name))
                changed = True
        # 6. Safety net: a medicine-like request with no outcome at all.
        if (draft is not None and not changed and not asking and not state.brand_check
                and draft.intent in (VoiceIntent.ADD_ITEM, VoiceIntent.SELECT_CANDIDATE)):
            _, _, rest = extract_quantity_unit(spoken)
            query = clean_medicine_query(rest)
            if (query and self._has_name_words(query) and not is_plain_negative(spoken)
                    and self._selection_only(query) is None
                    and not any(t in ORDINAL_WORDS for t in normalize_text(spoken).split())):
                found = self.matching.search(query)
                in_cart = any(c.medicine_id in cart for c in found.candidates)
                if found.candidates and not in_cart and normalize_text(query) not in known:
                    new("UNAVAILABLE", [], query)
                    state.unresolved = (state.unresolved + [query])[-20:]
                    logger.warning("voice.request.unaccounted spoken_len=%s", len(spoken))

    def _ledger_missing(self, voice, state) -> list[str]:
        """Requests not in the cart, by what the caller said (final audit)."""
        self._ledger_update(voice, state, "")
        cart = {i.medicine_id for i in voice.order_session.items}
        names: list[str] = []
        for r in state.requests:
            if r.status == "ADDED" or (r.status == "SKIPPED" and r.declined):
                continue
            if len(r.options) == 1 and set(r.options) & cart:
                continue  # added under a later request
            label = r.spoken
            if r.options and (not label or len(r.options) == 1):
                label = label if label and not r.options else (r.medicine_name or label)
            query = clean_medicine_query(extract_quantity_unit(label)[2]) or label
            found = self.matching.search(query) if query else None
            if found and found.status in ("EXACT_MATCH", "STRICT_MATCH") and len(found.candidates) == 1 \
                    and found.candidates[0].medicine_id in cart and len(r.options) <= 1:
                continue  # said again later and added
            names_offered = {self._option_name(o) for o in r.options}
            if len(r.options) > 1 and len(names_offered) == 1 and None not in names_offered:
                label = names_offered.pop()  # "CREMAFFIN": one brand, the variant undecided
            elif not r.options or len(r.options) > 1:
                label = query
            else:
                label = self._option_label(r.options[0]) or query
            if label and label not in names:
                names.append(label)
        return names

    def _option_label(self, medicine_id: str) -> str | None:
        """"ARACHITOL NANO SUGAR FREE", not just "ARACHITOL" (two variants)."""
        medicine = next((m for m in self.matching.repository.list_all_active() if m.medicine_id == medicine_id), None)
        if medicine is None:
            return None
        return spoken_name(MedicineMatchCandidate(medicine_id=medicine.medicine_id, medicine_name=medicine.medicine_name,
                                                  description=medicine.description or "", match_type="EXACT_NAME"))

    def _option_name(self, medicine_id: str) -> str | None:
        medicine = next((m for m in self.matching.repository.list_all_active() if m.medicine_id == medicine_id), None)
        return medicine.medicine_name if medicine is not None else None

    def _track_unresolved(self, state, heard: str, draft: TurnDraft, language: str) -> None:
        text = draft.assistant_text
        names = [m.group(1).strip().removeprefix("ठीक है, ") for m in self._NAMED_NOT_FOUND.finditer(text)]
        names = [n for n in names if not n.startswith(("यह", "This", "That"))]
        if not names and (text.startswith(not_found_text(language)) or "साफ़ सुनाई नहीं दिया" in text
                          or "did not catch the medicine" in text):
            query = " ".join(w for w in (self._parse_intent(heard, language, None).medicine_query or "").split()
                             if extract_quantity(w) is None)
            names = [query] if query else []
        with_strengths: list[str] = []
        for name in names:
            # Live call 2026-12-11 18:45: "जायलोमैट 900 के 2 पत्ते, जायलोमैट 450
            # के 3 पत्ते" was read back as one "जायलोमैट". Each strength said
            # right after the name is its own item not added.
            values = [m.group(1) for m in re.finditer(
                rf"(?<!\S){re.escape(name)}\s+(\d+(?:\.\d+)?)(?![\d.])", heard)
                if int(float(m.group(1))) > self.settings.max_order_item_quantity] if name else []
            values = list(dict.fromkeys(values))
            with_strengths += [f"{name} {v}" for v in values] if len(values) > 1 else [name]
        for name in with_strengths:
            # Live call 2026-12-10: "एम एल", "एमएल दें", "पहली वाली", "Hoon"
            # were read back as medicines not added. No name word: not one.
            if not self._has_name_word(name) or self._selection_only(name) is not None:
                continue
            if name and name not in state.unresolved:
                state.unresolved = (state.unresolved + [name])[-20:]

    def _shorten_repeat(self, state, draft: TurnDraft, language: str) -> TurnDraft:
        """The same "not found" / "unclear quantity" twice in a row: say it short.

        Live call (the client, 2026-11-22): the full "यह दवा हमारी लिस्ट में
        नहीं मिली। कृपया दवा का नाम दोबारा बताइए, जैसे डोलो 650 या ब्रूफेन
        400।" was said three times in a row.
        """
        text = draft.assistant_text
        short = None
        if text == state.last_reply:
            if text == not_found_text(language):
                short = _text("यह भी लिस्ट में नहीं मिली। दवा का नाम धीरे-धीरे बोलिए या उसकी स्पेलिंग बताइए। "
                              "नहीं चाहिए तो 'छोड़ दो' बोलें।",
                              "That is not in our list either. Say the name slowly or spell it, or say 'skip' to leave it.", language)
            elif (state.pending is not None and state.pending.kind == "candidate" and state.pending.candidates
                  and state.pending.match_status != "STRENGTH_GUESS"
                  and len({normalize_text(c.medicine_name) for c in state.pending.candidates}) == 1):
                name = state.pending.candidates[0].medicine_name
                short = _text(
                    f"{name} अभी तय नहीं हुई। {self._variant_question(state.pending.candidates, language)} "
                    "या यह दवा छोड़ने के लिए 'नहीं' बोलें।",
                    f"{name} is still open. {self._variant_question(state.pending.candidates, language)} "
                    "Or say 'no' to skip it.", language)
            elif (state.pending is not None and state.pending.kind == "candidate" and state.pending.candidates
                  and state.pending.match_status != "STRENGTH_GUESS"):
                names = list(dict.fromkeys(c.medicine_name for c in state.pending.candidates))
                short = self._which_medicine_prompt(names, language) + _text(
                    " या यह दवा छोड़ने के लिए 'नहीं' बोलें।", " Or say 'no' to skip it.", language)
            elif text == self._repeat_quantity_text(language):
                short = _text("कृपया सिर्फ़ एक मात्रा बताइए, जैसे दो पत्ते।",
                              "Please say just one quantity, for example two strips.", language)
        state.last_reply = text
        return replace(draft, assistant_text=short) if short else draft

    def _maybe_take_name(self, voice, state, text: str, language: str) -> TurnDraft | None:
        """The greeting asks for the caller's name; it is saved with the order.

        Optional: a caller who names a medicine straight away is served at
        once, and after two unclear answers the name is not asked again.
        """
        order_session = voice.order_session
        if (
            voice.status != ACTIVE
            or order_session.customer_name
            or order_session.items
            or state.pending is not None
            or state.name_asks >= 2
            or (voice.turn_count > 0 and state.name_asks == 0)
        ):
            return None
        if self.matching.suggestions_from_utterance(text):
            return None
        parsed = self._parse_intent(text, language, None)
        if parsed.intent not in (VoiceIntent.UNKNOWN, VoiceIntent.ADD_ITEM) and not is_only_fillers(text):
            return None
        name = extract_caller_name(text)
        if name is not None and parsed.medicine_query:
            result = self.matching.search(parsed.medicine_query)
            if result.status != "NOT_FOUND" or result.candidates:
                return None  # sounds like a medicine
        if name is None:
            # Only "हेलो" / "हाँ जी" (nothing but greeting words) asks again;
            # anything else is handled as an order request.
            if not is_only_fillers(text):
                return None
            state.name_asks += 1
            if state.name_asks >= 2:
                return TurnDraft(
                    intent=VoiceIntent.UNKNOWN,
                    language=language,
                    assistant_text=_text(
                        "कोई बात नहीं। कौन सी दवा चाहिए? दवा का नाम बताइए, जैसे डोलो 650 या ब्रूफेन 400।",
                        "No problem. Which medicine do you want? For example Dolo 650 or Brufen 400.",
                        language,
                    ),
                )
            return TurnDraft(
                intent=VoiceIntent.UNKNOWN,
                language=language,
                assistant_text=_text(
                    "जी, कृपया अपना नाम बताइए। या सीधे दवा का नाम बोलिए।",
                    "Sorry, please tell me your name, or say the medicine name.",
                    language,
                ),
            )
        order_session.customer_name = name[:255]
        state.name_asks = 2
        logger.info("voice.customer_name.saved chars=%s", len(name))
        return TurnDraft(
            intent=VoiceIntent.UNKNOWN,
            language=language,
            assistant_text=_text(
                f"धन्यवाद {name} जी। कौन सी दवा चाहिए, और कितनी? जैसे डोलो 650 दो पत्ते।",
                f"Thank you, {name}. Which medicine do you want, and how many? For example two strips of Dolo 650.",
                language,
            ),
        )

    @staticmethod
    def _brief(draft: TurnDraft) -> str:
        text = draft.assistant_text
        for marker in ("ऑर्डर में अभी", "The draft now has", "कौन सी दवा चाहिए", "Which medicine"):
            if marker in text:
                return text.split(marker, 1)[0].strip()
        return text

    def _handle_utterance(
        self,
        voice: VoiceSession,
        state: VoiceState,
        text: str,
        language: str,
        *,
        parsed: ParsedIntent | None = None,
    ) -> TurnDraft:
        if parsed is None and state.pending is not None and state.pending.kind == "quantity":
            text = without_do_verb(text)
        heard = text
        asked_done, state.completion_asked = state.completion_asked, False
        if parsed is None:
            checked = self._brand_check_turn(state, text, language)
            if isinstance(checked, TurnDraft):
                return checked
            if checked is not None:
                text = heard = checked
            collecting = self._collecting_turn(voice, state, text, asked_done, language)
            if isinstance(collecting, TurnDraft):
                return collecting
            if collecting is not None:
                text = heard = collecting
            understood = self._read_open_answer(voice, state, text, language)
            if isinstance(understood, TurnDraft):
                return understood
            if understood is not None:
                text = heard = understood
        if (parsed is None and state.pending is not None and state.pending.kind == "candidate"
                and len(state.pending.candidates) == 1
                and any(t in ORDINAL_WORDS for t in normalize_text(text).split())
                and self._selection_only(text) is not None):
            # "पहली वाली" to "क्या आपको AMLODAC AT चाहिए? हाँ या नहीं": no list
            # was offered. The open question is asked again; never a search.
            return TurnDraft(intent=VoiceIntent.SELECT_CANDIDATE, language=language,
                             assistant_text=self._pending_question(state.pending, language))
        if parsed is None and state.pending is None and self._selection_only(text) is not None:
            # "तीसरी वाली" with no choice open (closed, answered or never
            # asked): ask which medicine; never a medicine search, never a
            # "not in our list" record, never a pick from an old list.
            return TurnDraft(
                intent=VoiceIntent.SELECT_CANDIDATE,
                language=language,
                assistant_text=_text(
                    "अभी कोई विकल्प नहीं पूछा है। कौन सी दवा चाहिए, नाम बताइए।",
                    "There is no choice open right now. Which medicine do you want?",
                    language,
                ),
            )
        if parsed is None:
            text = self._without_filler_opening(self._normalize_heard(text))
            text = self._half_strength(text)
            more = self._add_more(voice, state, text, language) if state.pending is None else None
            if more is not None:
                return more
            ask = self._TRAILING_CONFIRM.search(text)
            if ask is not None and ask.start() > 0:
                rest = text[:ask.start()]
                if self._parse_intent(rest, language, None).medicine_query and extract_quantity_unit(rest)[0] is not None:
                    # "DR ORTHO OIL 60ML 5 add karo, order confirm karo": the new
                    # item first; the confirm becomes a fresh read-back once it
                    # is settled. An unreviewed change is never saved.
                    text = heard = rest
                    state.confirm_after = True
            named = self._maybe_take_name(voice, state, text, language) or self._explicit_name(
                voice, state, text, language
            )
            if named is not None:
                return named
            letters = [ch for ch in text if ch.isalpha()]
            if letters and sum(1 for ch in letters if ch.isascii() or "\u0900" <= ch <= "\u097f") < len(letters) / 2:
                follow = (
                    self._pending_question(state.pending, language) if state.pending is not None
                    else _text("कृपया दवा का नाम दोबारा बताइए, जैसे डोलो 650 दो पत्ते।", "Please say the medicine again, for example two strips of Dolo 650.", language)
                )
                return TurnDraft(
                    intent=VoiceIntent.UNKNOWN,
                    language=language,
                    assistant_text=_text("माफ़ कीजिए, साफ़ सुनाई नहीं दिया। ", "Sorry, I could not hear that clearly. ", language) + follow,
                )
            if state.pending is not None and is_only_greeting(text):
                # Live call: "Hello" while a quantity was asked got the help
                # text. Repeat the question instead.
                return TurnDraft(
                    intent=VoiceIntent.SELECT_CANDIDATE,
                    language=language,
                    assistant_text=self._pending_question(state.pending, language),
                )
        if parsed is None and state.asked_together:
            together = self._confirm_together(voice, state, text, language)
            if together is not None:
                return together
        if parsed is None and voice.status == ACTIVE:
            parts = self._extract_list(heard) or self._split_medicines(text)
            if parts and not voice.order_session.customer_name and self._NAME_MARKER.search(text):
                name = extract_caller_name(re.split(r"[।.]", self._LIST_SEPARATOR.split(text)[0])[0])
                if name:
                    voice.order_session.customer_name = name[:255]
                    state.name_asks = 2
            if parts:
                parts = self._leading_count_answer(state, parts, language)
            if parts and state.pending is not None and self._continues_question(parts[0]):
                # Live call 2026-12-11: "थायरोनॉर्म 100 एमजी" ended one turn and
                # "के 5 पत्ते, थायरोनॉर्म 112 ..." began the next. The nameless
                # first part answers the open question; the rest is the list.
                state.queued = parts[1:] + state.queued
                text = parts[0]
                parts = None
                logger.info("voice.list.continuation queued=%s", len(state.queued))
            if parts:
                # Live call (the client): a whole list said while the AI was
                # asking about MAXTRA P was refused as "unclear quantity".
                if state.pending is not None:
                    # The open question is not lost: a quantity question waits
                    # its turn, an undecided choice is named in the read-back.
                    if state.pending.medicine_id:
                        self._defer(state, state.pending)
                    elif state.pending.candidates:
                        # Live call 2026-12-09: ATORVA GOLD 10, the first of a
                        # "did you mean" group, was lost when BRUFEN x3 was
                        # said next. The question stays open and is asked again.
                        self._keep_open(state, state.pending, language)
                state.pending = None
                state.queued = parts[1:] + state.queued
                text = parts[0]
                logger.info("voice.list.split parts=%s queued=%s", len(parts), len(state.queued))
        in_list = bool(state.queued)
        before = len(voice.order_session.items)
        draft = (in_list and self._form_answer(voice, state, text, language)) or self._fraction_strength_draft(
            state, text, language) or self._handle_text(
            voice, state, text, language, parsed=parsed
        )
        if in_list:
            self._ledger_update(voice, state, text, draft, part=True)
        said: list[str] = []
        while state.queued and voice.status == ACTIVE:
            if draft.intent in self._LIST_STOPPING_INTENTS and not (
                    draft.intent == VoiceIntent.UPDATE_ITEM and not is_correction_request(text)):
                # Live call 2026-12-11 (12 items): "ATORFIT 10 के 5 पत्ते, ATORFIT
                # 20 ..., THYRONORM 100": ATORFIT 10 was in the cart, its count
                # was updated and the other nine items were dropped. An update
                # said as one item of a list is that item; the list goes on.
                self._abandon_queue(state, language)  # confirm, cancel, a correction...: start over
                break
            if state.pending is None or len(voice.order_session.items) > before:
                brief = self._list_brief(draft, text, before, voice, language)
                if said:
                    for opener in ("ठीक है, ", "Okay, "):
                        brief = brief.removeprefix(opener)
                said.append(brief)
            if state.pending is not None:
                # A variant or quantity question waits; the rest of the list
                # is added first, then the open questions are asked in turn.
                self._park(state, self._parked(state.pending, draft, voice, before))
                state.pending = None
            text = state.queued.pop(0)
            before = len(voice.order_session.items)
            draft = self._form_answer(voice, state, text, language) or self._fraction_strength_draft(
                state, text, language) or self._handle_text(voice, state, text, language)
            self._ledger_update(voice, state, text, draft, part=True)
        if in_list and (state.open or said and state.pending is not None) and voice.status == ACTIVE and draft.intent not in self._LIST_STOPPING_INTENTS:
            return self._ask_open(voice, state, draft, text, before, said, language)
        if (said or in_list) and draft.intent in (VoiceIntent.ADD_ITEM, VoiceIntent.SELECT_CANDIDATE):
            if state.pending is None and not state.queued and len(voice.order_session.items) == before:
                # The last item of a list was not found: say so briefly.
                draft = replace(draft, order_summary=self._safe_summary(self.orders.get_summary(voice.order_session.session_id), language) if voice.order_session.items else None, assistant_text=self._list_brief(draft, text, before, voice, language) + " " + _text(
                    _COLLECT_NEXT_HI,
                    _COLLECT_NEXT_EN,
                    language,
                ))
            rest = draft.assistant_text
            if said:
                for opener in ("ठीक है, ", "Okay, "):
                    rest = rest.removeprefix(opener)
            draft = replace(draft, assistant_text=" ".join(said + [rest]))
        return draft

    _FRACTION_STRENGTH = re.compile(r"(?<!\S)(ढाई|साढ़े\s+\S+|डेढ़|\d+\.\d+)(?!\S)")

    def _fraction_strength_draft(self, state, text: str, language: str) -> TurnDraft | None:
        """No listed medicine has a 2.5 or 1.5 strength; "ढाई" must not be
        dropped and the 10MG pack added in its place."""
        if state.pending is not None:
            return None
        match = self._FRACTION_STRENGTH.search(text)
        if match is None:
            return None
        mentioned = self.matching.suggestions_from_utterance(text)
        names = list(dict.fromkeys(c.medicine_name for c in mentioned))
        if len(names) != 1:
            return None
        said = {"ढाई": "2.5", "डेढ़": "1.5"}.get(match.group(1), match.group(1))
        # THYRONORM 12.5 is listed: a decimal strength the catalogue has is
        # matched normally, never reported as missing.
        if any(re.search(rf"(?<![\d.]){re.escape(said)}(?![\d.])", f"{c.medicine_name} {c.description}")
               for c in mentioned):
            return None
        labels = " / ".join(spoken_name(c, alternatives=mentioned) for c in mentioned)
        # Named again in the read-back, like every other item not added.
        self._remember_unresolved(state, [f"{names[0]} {said}"])
        return TurnDraft(
            intent=VoiceIntent.ADD_ITEM,
            language=language,
            assistant_text=_text(
                f"{names[0]} {said} हमारी लिस्ट में नहीं है। लिस्ट में {labels} है।",
                f"{names[0]} {said} is not in our list. We have {labels}.",
                language,
            ),
        )

    def _list_brief(self, draft, part: str, before: int, voice, language: str) -> str:
        if len(voice.order_session.items) > before or draft.order_summary is not None and (
            "जोड़ दी" in draft.assistant_text or "Added" in draft.assistant_text
        ):
            return self._brief(draft)
        if draft.intent == VoiceIntent.UPDATE_ITEM:
            return draft.assistant_text  # "ATORFIT 10 अब 5 स्ट्रिप कर दी", never "not found"
        if "लिस्ट में नहीं है" in draft.assistant_text or "is not in our list" in draft.assistant_text:
            return draft.assistant_text
        if "पहले से ऑर्डर में है" in draft.assistant_text or "already in the order" in draft.assistant_text:
            return draft.assistant_text
        skipped = re.match(r"ठीक है, [^।]*? नहीं जोड़ी।|Okay, I did not add it\.", draft.assistant_text)
        if skipped:
            return skipped.group(0)
        heard = (self._parse_intent(part, language, None).medicine_query or part).strip()
        # "सोरबिलाइन तीन हमारी लिस्ट में नहीं मिली": say the name, not the count.
        heard = " ".join(re.sub(rf"(?<!\S){self._COUNT_WORD}(?!\S)", " ", heard, flags=re.IGNORECASE).split()) or heard
        heard = heard.upper() if heard.isascii() else heard
        return _text(f"{heard} हमारी लिस्ट में नहीं मिली।", f"{heard} is not in our list.", language)

    def _extract_list(self, text: str) -> list[str] | None:
        """Sarvam splits a spoken list into one request per medicine.

        Only lists (two or more items) are taken from it; one item, a yes/no,
        a confirmation or a correction stays with the rule-based path.
        """
        if self._order_extractor is None:
            if self.settings.voice_order_extractor == "off":
                return None
            self._order_extractor = build_order_extractor(self.settings)
            if self._order_extractor is None:
                return None
        if (len(text.split()) < 4 or is_plain_affirmative(text) or is_plain_negative(text)
                or sounds_like_confirm(text) or is_strong_correction(text) or self._skip_without_count(text)):
            return None
        parts = self._order_extractor.extract(text)
        if not parts or len(parts) < 2:
            return None
        return [self._normalize_heard(part) for part in parts]

    @staticmethod
    def _park(state, parked) -> None:
        # The same medicine said again in a list: keep only the newest question.
        key = VoiceService._one_medicine(parked)
        if key is not None:
            state.open = [o for o in state.open if VoiceService._one_medicine(o) != key]
        state.open = (state.open + [parked])[-20:]

    @staticmethod
    def _one_medicine(pending):
        """The one medicine a question is about, or None when it offers a choice."""
        if pending.medicine_id is not None:
            return pending.medicine_id
        ids = {c.medicine_id for c in pending.candidates or []}
        return ids.pop() if len(ids) == 1 else None

    @staticmethod
    def _parked(pending, draft, voice, before):
        if pending.prompt or len(voice.order_session.items) > before:
            return pending
        prompt = draft.assistant_text.removeprefix("ठीक है, ").removeprefix("Okay, ")
        return pending.model_copy(update={"prompt": prompt})

    _FILLER_OPENERS = frozenset(normalize_text(w) for w in ("अभी", "और", "करना", "करनी", "ऐड", "add"))

    def _without_filler_opening(self, text: str) -> str:
        """"अभी और ऐड करना है, ब्रोफेन 200 के 5 पत्ते" -> the medicine part only.

        Only an opening made of filler words with one of "अभी/और/करना/ऐड";
        "हाँ, ..." and "बस, ..." keep their meaning.
        """
        opening, sep, rest = text.partition(",") if "," in text else text.partition("।")
        words = set(normalize_text(opening).split())
        if (sep and rest.strip() and words and self._is_list_filler(opening)
                and words & self._FILLER_OPENERS and not words & (self._YES_WORDS | {normalize_text("बस")})):
            return rest.strip()
        return text

    @staticmethod
    def _sure_guess(pending) -> bool:
        return (pending is not None and pending.match_status == "STRENGTH_GUESS"
                and pending.quantity is not None and len(pending.candidates) == 1)

    _ADD_MORE = re.compile(r"(?<!\S)(?:और|भी|aur|bhi|more|extra|एक्स्ट्रा|अतिरिक्त|additional)(?!\S)", re.IGNORECASE)

    _MORE_REQUEST = re.compile(
        r"^(?P<name>.*?)\s*(?P<qty>\d{1,3}|\S+)\s+(?P<unit>(?:पत्ते|स्ट्रिप|बोतल|डिब्बे|गोली)\s+)?"
        r"(?:और|aur|more)\s+(?:जोड़ो|जोड़ दो|जोड़ दीजिए|ऐड करो|ऐड कर दो|add करो|add|डाल दो|चाहिए|दे दो|दीजिए)\s*[।.]?$",
        re.IGNORECASE,
    )

    _HALF = re.compile(r"(?<!\S)साढ़े\s+(\S+)(?=\s+(?:के|की|का|एमजी|mg|ke|ki)(?!\S)|\s*$)", re.IGNORECASE)

    def _half_strength(self, text: str) -> str:
        """"थायरोनॉर्म साढ़े बारह के 5 पत्ते" is THYRONORM 12.5: "साढ़े N" before
        के / एमजी is a strength. A catalogue strength must still match it."""
        def half(match):
            word = match.group(1)
            number = int(word) if word.isdigit() else QUANTITY_WORDS.get(normalize_text(word))
            return f"{number}.5" if number else match.group(0)
        return self._HALF.sub(half, unicodedata.normalize("NFC", text))

    def _add_more(self, voice, state, text: str, language: str) -> TurnDraft | None:
        """"चार और जोड़ो" / "डोलो 650 चार और जोड़ो": four more of that item
        (named, or the last one added). The count is added, not set."""
        match = self._MORE_REQUEST.search(" ".join(unicodedata.normalize("NFC", text).split()))
        if match is None or not voice.order_session.items:
            return None
        word = match.group("qty")
        more = int(word) if word.isdigit() else QUANTITY_WORDS.get(normalize_text(word))
        if not more:
            return None
        name = match.group("name").strip(" ,")
        items = voice.order_session.items
        if name:
            ids = {c.medicine_id for c in self.matching.search(name).candidates}
            found = [i for i in items if i.medicine_id in ids]
        else:
            found = [i for i in items if i.id == state.last_item_id] or items[-1:]
        if len(found) != 1:
            return None
        item = found[0]
        total = item.quantity + more
        order_session = self.orders.update_item(voice.order_session.session_id, item.id,
                                                OrderItemUpdate(quantity=total, unit=OrderUnit(item.unit)))
        state.summary_digest = None
        state.last_item_id = item.id
        unit_word = _unit_label(OrderUnit(item.unit), language)
        label = spoken_name(item.medicine.medicine_name, item.medicine.description)
        return TurnDraft(intent=VoiceIntent.UPDATE_ITEM, language=language, assistant_text=_text(
            f"ठीक है, {label} की {more} {unit_word} और जोड़ दी, अब कुल {total}।",
            f"Okay, {more} more {unit_word} of {label}, {total} in all.", language),
            order_summary=self._safe_summary_from_session(order_session, language))

    def _restated_count(self, voice, state, candidate, quantity, unit, text: str, language: str) -> TurnDraft | None:
        """A medicine already in the order said again with another count and no
        "और / भी / more": the caller is restating, so the count is set, not added
        (live call 2026-12-09: AMLODAC 10 x4, then the list again with x5 made 9)."""
        item = next((i for i in voice.order_session.items if i.medicine_id == candidate.medicine_id
                     and i.unit == unit.value), None)
        if item is None or item.quantity == quantity or self._ADD_MORE.search(normalize_text(text)):
            return None
        order_session = self.orders.update_item(voice.order_session.session_id, item.id,
                                                OrderItemUpdate(quantity=quantity, unit=unit))
        state.summary_digest = None
        state.last_item_id = item.id
        label, unit_word = spoken_name(candidate), _unit_label(unit, language)
        return TurnDraft(intent=VoiceIntent.UPDATE_ITEM, language=language, assistant_text=_text(
            f"ठीक है, {label} अब {quantity} {unit_word} कर दी।", f"Okay, {label} is now {quantity} {unit_word}.", language),
            order_summary=self._safe_summary_from_session(order_session, language))

    def _brand_check_turn(self, state, text: str, language: str):
        """Live call 2026-12-11: Sarvam wrote AMLODAC as "एमलोडॉप" five times;
        every item was "not found". One question for the name, asked after the
        clear items of the list are taken; the items with the name wait for
        the caller's answer. Nothing is added without "हाँ"."""
        check = state.brand_check
        if check:
            if not check.get("open"):
                return None  # not asked yet: asked when no other question is open
            said = check["text"]
            if is_plain_affirmative(text) or normalize_text(check["brand"]) in normalize_text(text):
                state.brand_check = None
                said = re.sub(rf"(?<!\S){re.escape(check['word'])}(?=$|[\s,।.?!])", check["brand"].lower(), said)
                logger.info("voice.brand_check.confirmed brand=%s", check["brand"])
                return self.matching.latinize(said)
            if is_plain_negative(text):
                state.brand_check = None
                return said
            # Live call 2026-12-11 18:45: the caller went on with "सीरोम 500 के
            # 4 पत्ते"; the AMLODAC items were lost. This turn is taken as said
            # and the name question is asked again after it.
            check["open"] = False
            return text
        if state.pending is not None and self._continues_question(text):
            return None
        found = self.matching.near_brand(text)
        if found is None:
            return None
        word, brand = found
        for part in re.split(r"[,।]", text):
            if word not in part:
                continue
            quantity, unit, rest = extract_quantity_unit(self._normalize_heard(part))
            query = clean_medicine_query(rest)
            result = self.matching.search(query) if query else None
            if result and result.candidates and (
                    result.status in ("EXACT_MATCH", "STRICT_MATCH")
                    or self._clear_direct_add(query, part, result.candidates[0], quantity, unit)):
                if normalize_text(result.candidates[0].medicine_name).split()[0].split("-")[0] == brand.lower().split("-")[0]:
                    # Live call 2026-12-12 (call 72): "एम्ब्लोडेक 10" was taken as
                    # AMLODAC 10, but "एम्ब्लोडेक एटी / सीएच / डी" in the same list
                    # were lost. The matcher already heard this word as the brand,
                    # so it is that brand in every item of the list.
                    logger.info("voice.brand_check.heard_in_list brand=%s", brand)
                    said = re.sub(rf"(?<!\S){re.escape(word)}(?=$|[\s,।.?!])", brand.lower(), text)
                    return self.matching.latinize(said)
                return None  # the matcher already takes this name with its count
        parts = [p.strip() for p in re.split(r"[,।]", text) if p.strip()]
        held = [p for p in parts if word in p]
        rest = [p for p in parts if word not in p]
        state.brand_check = {"word": word, "brand": brand, "text": ", ".join(held), "open": False}
        logger.info("voice.brand_check.asked brand=%s", brand)
        if rest and any(self._has_name_word(p) for p in rest):
            # Live call 2026-12-11 18:45: DOLO 650 in the same list waited for
            # the AMLODAC answer. The clear items are taken now.
            return ", ".join(rest)
        state.brand_check["open"] = True
        return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language, assistant_text=_text(
            f"एक बात पूछनी है: क्या आप {brand} बोल रहे हैं? हाँ या नहीं बोलें।",
            f"Just to check: do you mean {brand}? Please say yes or no.", language))

    def _ask_brand_check(self, state, draft: TurnDraft, language: str) -> TurnDraft:
        """The held name question, at the end of a turn with no other question open."""
        check = state.brand_check
        if not check or check.get("open") or state.pending is not None or state.queued:
            return draft
        check["open"] = True
        text = draft.assistant_text.strip()
        for tail in ("आगे बताइए।", "What else?"):
            text = text.removesuffix(tail).strip()
        return replace(draft, assistant_text=(text + " " + _text(
            f"क्या आप {check['brand']} बोल रहे हैं? हाँ या नहीं बोलें।",
            f"Do you mean {check['brand']}? Please say yes or no.", language)).strip())

    _ACK_WORDS = frozenset(normalize_text(w) for w in (
        "सही", "है", "हैं", "जी", "बिल्कुल", "बिलकुल", "ठीक", "एकदम", "correct", "right", "sahi", "hai", "ji",
        "theek", "thik",
    ))

    _LEADING_COUNT = re.compile(
        rf"^\s*((?:\d+|{_COUNT_WORD})\s+{_PACK_WORD}|\d+\s+(?:डब्बे|बॉक्स|box|boxes))\s+(?=\S)", re.IGNORECASE)

    def _leading_count_answer(self, state, parts: list[str], language: str) -> list[str]:
        """"5 डब्बे एट्रोफेट 10, 5 पत्ते ..." after a turn that ended "आरजीटॉल
        नैनो शुगर": the first count is the last medicine's, the rest of the
        part has its own count. The count answers that medicine's open
        question; it never goes to the next name or into a "10/5" strength."""
        match = self._LEADING_COUNT.match(parts[0])
        if match is None:
            return parts
        rest = parts[0][match.end():]
        if extract_quantity_unit(rest)[0] is None or not self._has_name_words(clean_medicine_query(
                extract_quantity_unit(rest)[2])):
            return parts
        last = next((r for r in reversed(state.requests) if r.status != "ADDED"), None)
        target = None
        if last is not None and last.status in self._OPEN_STATUSES and len(last.options) == 1:
            pool = ([state.pending] if state.pending is not None else []) + list(state.open) + list(state.deferred)
            target = next((q for q in pool if self._question_options(q) == last.options), None)
        if target is None:
            logger.info("voice.list.leading_count_unmatched")
            return [rest] + parts[1:]
        if target is not state.pending:
            state.open = [o for o in state.open if o is not target]
            state.deferred = [d for d in state.deferred if d is not target]
            if state.pending is not None:
                self._keep_open(state, state.pending, language)
            state.pending = target
        logger.info("voice.list.leading_count_to=%s", ",".join(last.options))
        return [match.group(1), rest] + parts[1:]

    def _continues_question(self, part: str) -> bool:
        """"के 5 पत्ते": a count with no name of its own."""
        quantity, _, rest = extract_quantity_unit(part)
        query = clean_medicine_query(rest)
        return quantity is not None and not (query and self._has_name_words(query)) \
            and not self.matching.suggestions_from_utterance(part)

    def _form_answer(self, voice, state, text: str, language: str):
        """"इंजेक्शन 5 बॉक्स" while "ARACHITOL INJ या NANO SUGAR FREE?" is open:
        only a form word and a count, and exactly one offered option has that
        form. Live call 2026-12-11: it was "not in our list"."""
        quantity, _, rest = extract_quantity_unit(text)
        forms = self._families(text)
        if quantity is None or not forms:
            return None
        form_words = set().union(*(self._FORM_FAMILIES[f] for f in forms))
        left = [w for w in normalize_text(clean_medicine_query(rest)).split() if fold_latin(w) not in form_words]
        if left:
            return None
        questions = ([state.pending] if state.pending is not None and state.pending.kind == "candidate" else []) + [
            q for q in state.open if q.kind == "candidate"]
        for question in questions:
            fits = [c for c in question.candidates if self._form_of(c) & forms]
            if len(fits) == 1:
                if question is not state.pending:
                    state.open = [o for o in state.open if o is not question]
                    if state.pending is not None:
                        self._keep_open(state, state.pending, language)
                    state.pending = question
                logger.info("voice.list.form_answer medicine_id=%s", fits[0].medicine_id)
                return self._add_picked(voice, state, question, fits[0], text, language)
        return None

    def _unclear_after_read_back(self, text: str) -> bool:
        """A short reply that is neither yes, no, a correction nor a medicine."""
        words = normalize_text(text).split()
        if words and len(words) <= 4 and all(w in self._ACK_WORDS for w in words) \
                and set(words) & {"सही", "बिल्कुल", "बिलकुल", "एकदम", "correct", "right", "sahi"}:
            return True  # "सही है" after the read-back: ask for the explicit yes
        if not words or len(words) > 3 or any(ch.isdigit() for ch in text):
            return False
        if is_plain_affirmative(text) or is_plain_negative(text) or is_correction_request(text):
            return False
        if sounds_like_confirm(text) or self._parse_intent(text, "hi", None).intent != VoiceIntent.ADD_ITEM:
            return False
        return not self.matching.suggestions_from_utterance(text) and not self.matching.search(text).candidates

    def _clear_direct_add(self, query: str, text: str, candidate, quantity, unit) -> bool:
        """A nearly heard name is added without a yes/no only when the count and
        pack are spoken, the pack fits the product, and the name is a clear
        winner over every other brand in the catalogue."""
        if not quantity or unit is None or not query:
            return False
        pack = default_unit_for(candidate.description)
        if pack is not None and unit != pack:
            return False
        # Scored with the spoken strength: "एम्लोडेक 10" is AMLODAC-10 beyond
        # doubt, "एम्लोडेक" alone is any AMLODAC.
        strengths = [t for t in sorted(extract_strength_tokens(text)) if t not in normalize_text(query).split()]
        # "साफी एमएल" for SAFI 100ML: the volume word is the size, not the name.
        name = " ".join(w for w in query.split() if normalize_text(w) not in {"एमएल", "ml", "मिली", "एम", "एल"}) or query
        if not any(ch.isdigit() for ch in candidate.medicine_name):
            strengths = []  # SAFI "100ML": the size is in the description, already matched strictly
        return self.matching.is_clear_winner(" ".join([name, *strengths]), candidate)

    def _recount_guess(self, state, text: str, language: str) -> TurnDraft | None:
        """"क्या आपको CETIRIZINE TAB की 10 स्ट्रिप चाहिए?" -> "नहीं, 5 स्ट्रिप कर लीजिए":
        a new count for the offered medicine. The count is changed and the
        question asked again; nothing is added without a yes (live call 2026-12-09)."""
        pending = state.pending
        if (pending is None or pending.kind != "candidate" or pending.match_status != "STRENGTH_GUESS"
                or len(pending.candidates) != 1 or state.asked_together):
            return None
        quantity, unit, rest = extract_quantity_unit(text)
        if quantity is None or unit is None or extract_strength_tokens(text):
            return None
        leftover = [w for w in normalize_text(rest).split() if w not in self._RECOUNT_FILLER]
        if leftover or self.matching.suggestions_from_utterance(text):
            return None
        state.pending = pending.model_copy(update={"quantity": quantity, "unit": unit, "retries": 0, "prompt": None})
        return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language, candidates=list(pending.candidates),
                         assistant_text=self._strength_guess_question(state.pending, language))

    _RECOUNT_FILLER = frozenset(normalize_text(w) for w in (
        "नहीं", "नही", "ना", "जी", "हाँ", "हां", "बस", "कर", "करो", "करें", "कर दो", "कर दें", "दो", "दें", "दीजिए",
        "लीजिए", "लो", "लें", "चाहिए", "कीजिए", "रखो", "रखिए", "सिर्फ", "सिर्फ़", "केवल", "no", "nahi", "ji",
        "kar", "do", "dijiye", "lijiye", "chahiye", "only", "just", "make", "it", "की", "के", "का"))

    def _together_question(self, state, language: str) -> str | None:
        """Several "did you mean X?" questions with their counts: ask them as one."""
        state.asked_together = 0
        if state.deferred or not self._sure_guess(state.pending):
            return None
        group = [state.pending]
        for item in state.open:
            if not self._sure_guess(item):
                break
            group.append(item)
        if len(group) < 2:
            return None
        state.asked_together = len(group)
        parts_hi, parts_en = [], []
        for item in group:
            candidate = item.candidates[0]
            unit = _guess_unit(item.unit, candidate)
            parts_hi.append(f"{spoken_name(candidate)} की {item.quantity} {_unit_label(unit, 'hi')}")
            parts_en.append(f"{item.quantity} {_PLURAL_EN[OrderUnit(unit).value]} of {spoken_name(candidate)}")
        return _text(
            "क्या आपको " + ", ".join(parts_hi[:-1]) + " और " + parts_hi[-1] + " चाहिए? हाँ या नहीं बोलें।",
            "Do you want " + ", ".join(parts_en[:-1]) + " and " + parts_en[-1] + "? Please say yes or no.",
            language,
        )

    def _confirm_together(self, voice, state, text: str, language: str) -> TurnDraft | None:
        """The answer to a question about several medicines at once."""
        count, state.asked_together = state.asked_together, 0
        if count < 2 or state.pending is None:
            return None
        if not is_plain_affirmative(text):
            if is_plain_negative(text):
                return TurnDraft(intent=VoiceIntent.SELECT_CANDIDATE, language=language, assistant_text=_text(
                    "ठीक है, एक-एक करके पूछता हूँ। ", "Okay, one at a time. ", language,
                ) + self._pending_question(state.pending, language), candidates=list(state.pending.candidates))
            return None
        names, draft = [], None
        for _ in range(count):
            if not self._sure_guess(state.pending):
                break
            draft = self._handle_text(voice, state, "हाँ", language)
            names.append(self._brief(draft).removeprefix("ठीक है, ").removeprefix("Okay, "))
        if draft is None:
            return None
        tail = re.split(r"(?:आइटम हैं।|line item\(s\)\.)\s*", draft.assistant_text, maxsplit=1)[-1]
        return replace(draft, assistant_text=_text("ठीक है, ", "Okay, ", language) + " ".join(names) + " " + tail)

    @staticmethod
    def _open_name(pending) -> str:
        if pending.medicine_name:
            return pending.medicine_name
        if pending.candidates:
            names = list(dict.fromkeys(c.medicine_name for c in pending.candidates))
            if len(names) > 1 and pending.requested_text:
                said = pending.requested_text
                return said.upper() if said.isascii() else said  # "AMLODAC-10" was only an option
            return names[0]
        return pending.requested_text or ""

    def _ask_open(self, voice, state, draft, text, before, said, language) -> TurnDraft:
        """The whole list is in: say what was added, then the first open question."""
        if state.pending is None or len(voice.order_session.items) > before:
            brief = self._list_brief(draft, text, before, voice, language)
            if said:
                for opener in ("ठीक है, ", "Okay, "):
                    brief = brief.removeprefix(opener)
            said.append(brief)
        if state.pending is not None:
            self._park(state, self._parked(state.pending, draft, voice, before))
            state.pending = None
        waiting = len(state.open) + len(state.deferred)
        resumed = self._resume_deferred(state)
        question = self._together_question(state, language) or self._deferred_question(resumed, language)
        if state.asked_together:
            waiting -= state.asked_together - 1
        intro = _text("अब बाकी दवाइयाँ एक-एक करके पूछती हूँ। ", "Now the rest, one by one. ", language) if waiting > 1 else ""
        summary = (
            self._safe_summary(self.orders.get_summary(voice.order_session.session_id), language)
            if voice.order_session.items else None
        )
        return TurnDraft(
            intent=VoiceIntent.SELECT_CANDIDATE if resumed.kind == "candidate" else VoiceIntent.ADD_ITEM,
            language=language,
            # One sentence once: "X हमारी लिस्ट में नहीं मिली" was said twice.
            assistant_text=" ".join(list(dict.fromkeys(said)) + [intro + question]).strip(),
            candidates=list(resumed.candidates),
            order_summary=summary,
        )

    def _handle_text(
        self,
        voice: VoiceSession,
        state: VoiceState,
        text: str,
        language: str,
        *,
        parsed: ParsedIntent | None = None,
    ) -> TurnDraft:
        if parsed is None:
            parsed = self._parse_intent(text, language, state.pending)

        rest = ""
        if self._CONTINUE_ORDER.search(text):
            rest = re.sub(r"^[\s,.।]*(?:भी\s+)?(?:चाहिए|चाहिये|chahiye)?[\s,.।]*", "",
                          self._CONTINUE_ORDER.split(text, 1)[-1])
        if rest and (self.matching.suggestions_from_utterance(rest) or extract_quantity_unit(rest)[0] is not None):
            # Live Exotel call 12:57: "हाँ और दवाई भी चाहिए। जीरोम 500 के चार
            # पत्ते ऐड कर दो" read the order back. The new item is handled.
            state.summary_digest = None
            first_word = (normalize_text(text).split() or [""])[0]
            said = ""
            if (state.pending is not None and state.pending.match_status == "STRENGTH_GUESS"
                    and is_plain_affirmative(first_word)):
                guess, state.pending = state.pending, None
                said = self._brief(self._add_candidate(voice, state, guess.candidates[0], guess.quantity, guess.unit, language)) + " "
            draft = self._handle_utterance(voice, state, rest, language)
            return replace(draft, assistant_text=said + draft.assistant_text) if said else draft
        if (self._CONTINUE_ORDER.search(text) and not self.matching.suggestions_from_utterance(text)
                and extract_quantity_unit(text)[0] is None):
            # Live call: "हाँ, और दवाई भी चाहिए" read the order back as final.
            state.summary_digest = None
            first_word = (normalize_text(text).split() or [""])[0]
            if (state.pending is not None and state.pending.match_status == "STRENGTH_GUESS"
                    and is_plain_affirmative(first_word)):
                # "हाँ, और दवाई भी चाहिए" to "क्या आपको BRUFEN 200MG चाहिए?": yes, and more.
                guess, state.pending = state.pending, None
                added = self._add_candidate(voice, state, guess.candidates[0], guess.quantity, guess.unit, language)
                if state.pending is None:
                    return replace(added, assistant_text=self._brief(added) + _text(
                        " और कौन सी दवा चाहिए?", " Which other medicine?", language))
                return added
            follow = (self._pending_question(state.pending, language) if state.pending is not None
                      else _text("और कौन सी दवा चाहिए? नाम और मात्रा बताइए।",
                                 "Which other medicine do you want? Say its name and quantity.", language))
            return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language,
                             assistant_text=_text("जी, बताइए। ", "Sure. ", language) + follow)

        said_yes = (normalize_text(text).split() or [""])[0] in self._YES_WORDS
        if (self._TENTATIVE_CONFIRM.search(text) and not self._CLEAR_CONFIRM.search(text)
                and voice.order_session.items
                and voice.status == ACTIVE
                # Client call 2026-12-08: "हाँ, कन्फर्म करूँ।" right after the
                # read-back is a yes; without "हाँ" it is still a question.
                and not (said_yes and state.summary_digest and not text.rstrip().endswith("?"))):
            # Live call: "कन्फर्म कर दूं।" saved the order. A question or "shall
            # I" is not a go-ahead: read the order and ask for a clear yes.
            state.pending = None
            self._abandon_queue(state, language)
            if state.summary_digest is not None and state.guard.can_confirm(state.summary_digest):
                # Live call 2026-12-09: the order was just read back; reading
                # it again was a repeat. One short yes/no question instead.
                return TurnDraft(intent=VoiceIntent.SHOW_SUMMARY, language=language, assistant_text=_text(
                    "क्या ऑर्डर कन्फर्म कर दूँ? हाँ या नहीं बोलें।",
                    "Shall I confirm the order? Please say yes or no.", language))
            draft = self._show_summary(voice, state, language)
            return replace(draft, assistant_text=draft.assistant_text + _text(
                " पक्का करने के लिए साफ़ बोलें: हाँ, कन्फर्म करो।",
                " To place it, say clearly: yes, confirm.", language))

        if (
            state.pending is not None
            and voice.order_session.items
            and is_nothing_more(text)
            and not is_plain_negative(text)
            and not is_skip_request(text)
        ):
            # Live call: "बस" while MAXTRA P's variant was asked repeated the
            # question. The caller is done: drop that item, read the order.
            # It is named with the others not added (it was never declined).
            pending = state.pending
            open_names = ([f"{pending.medicine_name} {pending.description or ''}".strip()] if pending.medicine_name
                          else [pending.candidates[0].medicine_name] if pending.candidates else [])
            self._remember_unresolved(state, open_names)
            state.pending = None
            if state.queued:
                # Recording R2 (Plivo stream): "बस" to CEROM's yes/no dropped
                # the DUPHALAC the caller had named clearly in the same list.
                # Only the asked item is dropped; the rest of the list goes on.
                return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language,
                                 assistant_text=_text("ठीक है, वह दवा नहीं जोड़ी।", "Okay, I did not add it.", language))
            self._abandon_queue(state, language, deferred=True)
            draft = self._show_summary(voice, state, language)
            return replace(draft, assistant_text=_text(
                "ठीक है, वह दवा नहीं जोड़ी। ", "Okay, I did not add it. ", language,
            ) + draft.assistant_text)

        # "बस" (that's all) to a question with nothing ordered: the caller is
        # done with that item. Asking it again kept the call in a loop once
        # BRUFEN 215 (not listed) was read as BRUFEN.
        just_bas = (state.pending is not None and not voice.order_session.items
                    and normalize_text(text) in ("बस", "bas", "bus"))
        if state.pending is not None and (is_plain_negative(text) or is_skip_request(text) or just_bas
                                          or self._skips_named_pending(text, state.pending)):
            # "नहीं" to "BRUFEN 200MG चाहिए या 400MG?" or to a quantity
            # question drops that item only; the order stays as it is.
            # "छोड़ दो" / "अभी नहीं" / "बाद में" / "skip" likewise: only the asked
            # medicine is left out, never re-asked, never listed as unresolved.
            skipped = self._open_name(state.pending)
            if skipped:
                state.unresolved = [n for n in state.unresolved if normalize_text(n) != normalize_text(skipped)]
            state.pending = None
            resumed = self._resume_deferred(state)
            if resumed is not None:
                return TurnDraft(
                    intent=VoiceIntent.ADD_ITEM,
                    language=language,
                    assistant_text=_text(
                        f"ठीक है, {skipped or 'वह दवा'} नहीं जोड़ी। अब " + self._deferred_question(resumed, "hi"),
                        "Okay, I did not add it. Next: " + self._deferred_question(resumed, "en"),
                        language,
                    ),
                )
            if state.queued:
                return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language,
                                 assistant_text=_text(f"ठीक है, {skipped or 'वह दवा'} नहीं जोड़ी।", "Okay, I did not add it.", language))
            if voice.order_session.items:
                return TurnDraft(
                    intent=VoiceIntent.ADD_ITEM,
                    language=language,
                    assistant_text=_text(
                        f"ठीक है, {skipped or 'वह दवा'} नहीं जोड़ी। " + _COLLECT_NEXT_HI,
                        "Okay, I did not add it. " + _COLLECT_NEXT_EN,
                        language,
                    ),
                )
            if just_bas:
                return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language, assistant_text=_text(
                    f"ठीक है, {skipped or 'वह दवा'} नहीं जोड़ी। कौन सी दवा चाहिए? दवा का नाम बताइए।",
                    "Okay, I did not add it. Which medicine do you want? Say its name.", language))
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                assistant_text=_text(
                    f"ठीक है, {skipped or 'वह दवा'} नहीं जोड़ी। कौन सी दवा चाहिए?",
                    "Okay, I did not add it. Which medicine do you want?",
                    language,
                ),
            )

        if state.pending is None and not voice.order_session.items and is_nothing_more(text):
            if "दवा का नाम बताइए" in state.last_reply or "Please say its name" in state.last_reply:
                # Plivo stream R5: "बस" again and again with nothing ordered got
                # the same question every time. The caller is done: end the call.
                return self._handle_end(voice, state, language)
            return TurnDraft(
                intent=VoiceIntent.UNKNOWN,
                language=language,
                assistant_text=_text(
                    "ठीक है। कौन सी दवा चाहिए? दवा का नाम बताइए।",
                    "Okay. Which medicine do you want? Please say its name.",
                    language,
                ),
            )
        if state.pending is None and voice.order_session.items and is_nothing_more(text):
            if state.summary_digest is None:
                # "नहीं" to "आगे बताइए" (or the old "और कोई दवा चाहिए?") means
                # "nothing more": read the order back for confirmation. It used
                # to start a correction, and every "कन्फर्म" after was refused.
                return self._show_summary(voice, state, language)
            # "नहीं" to the read-back: something is wrong. Ask what, without
            # blocking a later confirm.
            state.summary_digest = None
            return TurnDraft(
                intent=VoiceIntent.UPDATE_ITEM,
                language=language,
                assistant_text=_text(
                    "ठीक है। क्या बदलना है? दवा का नाम और नई मात्रा बताइए, या कोई और दवा बताइए।",
                    "Okay. What should I change? Say the medicine and the new quantity, or another medicine.",
                    language,
                ),
            )

        if state.pending is not None and is_plain_affirmative(text) and (
            (state.pending.kind != "candidate" and state.pending.quantity is None)
            or (state.pending.kind == "candidate" and state.pending.match_status != "STRENGTH_GUESS"
                and len(state.pending.candidates) > 1)
        ):
            return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language,
                             assistant_text=self._pending_question(state.pending, language))

        if (
            state.pending is not None
            and state.pending.match_status == "STRENGTH_GUESS"
            and is_plain_affirmative(text)
        ):
            guess = state.pending
            state.pending = None
            self._log_matching("strength_guess", text, guess.candidates, guess.candidates[0], "CONFIRMED")
            return self._add_candidate(
                voice, state, guess.candidates[0], guess.quantity, guess.unit, language
            )

        if (
            state.pending is None
            and state.summary_digest is not None
            and state.guard.can_confirm(state.summary_digest)
            and sounds_like_confirm(text)
        ):
            # Live calls: after "सही हो तो कन्फर्म कहें" Whisper wrote कन्फर्म as
            # "GUNFORM" / "PANFAM", the agent said "not found" and the order was
            # lost at the last step. Only right after the read-back.
            if re.search(r"(?<!\S)(?:confirm|confirmed|कन्फर्म|कंफर्म|कनफर्म)(?!\S)", normalize_text(text)):
                return self._handle_confirm(voice, state, language)
            # "GUNFORM" / "PANFAM" only sound like it. The final, irreversible
            # step is never taken on a guess: one short yes/no first.
            logger.info("voice.confirm.sound_alike_asked")
            return TurnDraft(intent=VoiceIntent.SHOW_SUMMARY, language=language, assistant_text=_text(
                "क्या ऑर्डर कन्फर्म कर दूँ? हाँ या नहीं बोलें।",
                "Shall I confirm the order? Please say yes or no.", language))

        if (
            state.pending is None
            and state.summary_digest is not None
            and state.guard.can_confirm(state.summary_digest)
            and self._unclear_after_read_back(text)
        ):
            # "हम्म" / "अच्छा" after the read-back: one short yes/no, not the
            # whole summary again and not "medicine not found".
            return TurnDraft(intent=VoiceIntent.SHOW_SUMMARY, language=language, assistant_text=_text(
                "क्या ऑर्डर कन्फर्म कर दूँ? हाँ या नहीं बोलें।", "Shall I confirm the order? Please say yes or no.",
                language))

        recount = self._recount_guess(state, text, language)
        if recount is not None:
            return recount

        # Correction markers take precedence over optional LLM/add classification,
        # but never over an explicit control phrase. Hindi/English confirmation
        # phrases such as "confirm kar do" contain correction words ("kar do").
        control_intents = {
            VoiceIntent.CONFIRM_ORDER,
            VoiceIntent.CANCEL_ORDER,
            VoiceIntent.SHOW_SUMMARY,
            VoiceIntent.END_CALL,
            VoiceIntent.HELP,
        }
        if (state.pending is None and voice.status == ACTIVE and voice.order_session.items
                and self._skip_without_count(text) and not self._mentions_cart_item(voice, text)):
            # "ठीक है, जाइलो मैन नहीं चाहिए, उसे छोड़ दो, बाकी ऑर्डर रखो" after
            # "not in our list": the unknown item is left out, nothing is added
            # or guessed, and the order is read back.
            return self._show_summary(voice, state, language)
        if (
            is_correction_request(text)
            and voice.status == ACTIVE
            # Live Exotel call 12:57: "हाँ हाँ दोनों 650 की चार की जगह सात तक"
            # right after the read-back confirmed the order unchanged.
            and (parsed.intent not in control_intents or is_strong_correction(text))
            and (is_strong_correction(text) or self._mentions_cart_item(voice, text))
        ):
            state.guard.correction_started()
            state.summary_digest = None
            state.pending = None
            try:
                return self._handle_update(voice, state, ParsedIntent(intent=VoiceIntent.UPDATE_ITEM), text, language)
            except (OrderError, ValidationError):
                return TurnDraft(intent=VoiceIntent.UPDATE_ITEM, language=language,
                    assistant_text=_text("बदलाव पूरा नहीं हुआ। दवा, नई मात्रा और इकाई बताएं।", "The correction was not applied. Specify the medicine, new quantity and unit.", language))

        if parsed.intent == VoiceIntent.UPDATE_ITEM:
            state.guard.correction_started()
            state.summary_digest = None

        if parsed.intent == VoiceIntent.CONFIRM_ORDER:
            return self._handle_confirm(voice, state, language)
        if parsed.intent == VoiceIntent.CANCEL_ORDER:
            return self._handle_cancel(voice, state, language)
        if parsed.intent == VoiceIntent.SHOW_SUMMARY:
            return self._show_summary(voice, state, language)
        if parsed.intent == VoiceIntent.END_CALL:
            return self._handle_end(voice, state, language)
        if parsed.intent == VoiceIntent.HELP:
            return self._handle_help(state, language)
        if (
            parsed.intent == VoiceIntent.ADD_ITEM
            and has_ambiguous_quantity(text)
            and not self._has_ambiguous_strength_only(text)
        ):
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                assistant_text=self._repeat_quantity_text(language),
            )

        if state.pending is not None:
            if state.pending.kind == "candidate":
                return self._handle_candidate_pending(
                    voice, state, text, language
                )
            return self._handle_quantity_pending(
                voice, state, text, language
            )

        strength_value = self._strength_only_value(text)
        if strength_value is not None:
            return self._offer_by_strength(voice, state, strength_value, language)
        guess = self._strength_with_count(text)
        if guess is not None:
            value, guess_quantity, guess_unit = guess
            return self._offer_by_strength(
                voice, state, value, language, guess_quantity, guess_unit, ask_first=True
            )
        if parsed.intent == VoiceIntent.SELECT_CANDIDATE:
            return TurnDraft(
                intent=VoiceIntent.SELECT_CANDIDATE,
                language=language,
                assistant_text=_text(
                    "कौन सी दवा चाहिए? कृपया दवा का नाम बताएं, जैसे ब्रूफेन 400।",
                    "Which medicine do you want? Please say its name, for example BRUFEN 400.",
                    language,
                ),
            )
        if parsed.intent == VoiceIntent.UPDATE_ITEM:
            return self._handle_update(
                voice, state, parsed, text, language
            )
        if parsed.intent == VoiceIntent.REMOVE_ITEM:
            return self._handle_remove(
                voice, state, text, language
            )
        if parsed.intent == VoiceIntent.ADD_ITEM:
            return self._handle_add(
                voice, state, parsed, text, language
            )
        return TurnDraft(
            intent=VoiceIntent.UNKNOWN,
            language=language,
            assistant_text=_text(
                "मैं समझ नहीं पाया। उदाहरण: ब्रूफेन दो स्ट्रिप जोड़ो, सारांश दिखाओ, या ऑर्डर कन्फर्म करो।",
                "I did not understand. For example: add two strips of BRUFEN, show summary, or confirm the order.",
                language,
            ),
        )

    def _parse_intent(
        self,
        text: str,
        language: str,
        pending: VoicePendingState | None,
    ) -> ParsedIntent:
        parser = self._intent_parser
        if parser is None:
            parser = build_intent_parser(self.settings)
            self._intent_parser = parser
        try:
            return parser.parse(
                text, language=language, pending=pending
            )
        except Exception as exc:
            logger.warning("Intent extraction failed: %s", exc)
            return DeterministicIntentParser().parse(
                text, language=language, pending=pending
            )

    # Live calls 2026-12-10: "डिस्पिरिन 2", "सेराटॉप लोशन 2", "साफी 100 एम एल की 2":
    # a count said with no unit at the end of the item.
    _TRAILING_COUNT = re.compile(
        r"(?:(?<=\s)(?:के|की|का|वाले|वाली|वाला|नंबर|ke|ki|ka|wale|wali)\s+)?"
        r"(?<![\d.])(?P<qty>[1-9]\d?)\s*[।.!,]?\s*$",
        re.IGNORECASE,
    )

    def _trailing_count(self, text: str, query: str) -> tuple[int, str] | None:
        """The final bare number is the count, unless it could be the strength
        or size of the medicine named ("एटोरफिट 20" stays ATORFIT 20, and then
        the count is asked)."""
        match = self._TRAILING_COUNT.search(text)
        if match is None or not query:
            return None
        quantity = int(match.group("qty"))
        if quantity > self.settings.max_order_item_quantity:
            return None
        before = text[: match.start()].rstrip(" ,।")
        if not re.search(r"[^\W\d_]", before):
            return None
        candidates = list(self.matching.search(query).candidates)
        candidates += self.matching.suggestions_from_utterance(before)
        if not candidates:
            return None
        family = candidates + list(self.matching.same_brand(candidates))
        number = re.compile(rf"(?<![\d.]){quantity}(?![\d])")
        if any(number.search(f"{c.medicine_name} {c.description or ''}") for c in family):
            return None
        return quantity, before

    def _handle_add(
        self,
        voice: VoiceSession,
        state: VoiceState,
        parsed: ParsedIntent,
        text: str,
        language: str,
    ) -> TurnDraft:
        quantity = parsed.quantity
        unit = parsed.unit
        if quantity is None and not parsed.medicine_id:
            counted = self._trailing_count(text, (parsed.medicine_query or "").strip())
            if counted is not None:
                quantity, text = counted
        if parsed.medicine_id:
            medicine = self.medicine_repository.get_by_medicine_id(
                parsed.medicine_id
            )
            if medicine is None or not medicine.is_active:
                return TurnDraft(
                    intent=VoiceIntent.ADD_ITEM,
                    language=language,
                    assistant_text=_text(
                        "यह medicine ID स्वीकृत कैटलॉग में नहीं मिली। कृपया दवा का नाम बताएं।",
                        "That medicine ID is not in the approved catalogue. Please say the medicine name.",
                        language,
                    ),
                )
            candidate = MedicineMatchCandidate(
                medicine_id=medicine.medicine_id,
                medicine_name=medicine.medicine_name,
                description=medicine.description,
                match_type="EXACT_NAME",
            )
            if not strictly_matches(
                candidate, self._selection_attributes(text, [candidate])
            ):
                self._log_matching("add_id", text, [candidate], None, "ATTRIBUTE_CONFLICT")
                return self._not_found_draft(state, language)
            self._log_matching("add_id", text, [candidate], candidate, "STRICT_MATCH")
            return self._add_candidate(
                voice, state, candidate, quantity, unit, language
            )

        query = (parsed.medicine_query or "").strip()
        if not query:
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                assistant_text=_text(
                    "कृपया दवा का नाम, मात्रा और इकाई बताएं, जैसे ब्रूफेन दो स्ट्रिप।",
                    "Please say the medicine name, quantity, and unit, for example two strips of BRUFEN.",
                    language,
                ),
            )

        mentioned = self.matching.suggestions_from_utterance(text)
        result = self.matching.search(query)
        if result.status == "NOT_FOUND" and not result.candidates and not mentioned:
            # "टेरॉम 500 की चार पत्री": the name alone is too far off, but the
            # spoken strength can confirm a numbered catalogue name (CEROM 500).
            limit = self.settings.max_order_item_quantity
            said = [w for w in normalize_text(normalize_spoken_strengths(text)).split() if w.isdigit() and int(w) > limit]
            if said:
                retry = self.matching.search(f"{query} {' '.join(said)}")
                if retry.candidates:
                    result = retry
        heard_names = {normalize_text(c.medicine_name) for c in mentioned}
        if (
            len(heard_names) == 1
            and result.candidates
            and {normalize_text(c.medicine_name) for c in result.candidates} != heard_names
        ):
            # "नेबीस्टार 5 के 50 पत्ते": the query lost the "5" and found
            # NEBISTAR; the caller named NEBISTAR-5.
            result = result.model_copy(update={
                "status": "EXACT_MATCH" if len(mentioned) == 1 else "CLARIFICATION_REQUIRED",
                "candidates": mentioned,
            })
        if result.status == "NOT_FOUND":
            if mentioned:
                selected = self._exact_name_with_strength(mentioned, query, text)
                if selected is not None:
                    self._log_matching("add_alias", text, mentioned, selected, "STRICT_MATCH")
                    return self._add_candidate(
                        voice, state, selected, quantity, unit, language
                    )
                result = result.model_copy(update={"candidates": mentioned})
        if result.status == "EXACT_MATCH":
            selected = select_strict_candidate(
                result.candidates,
                self._selection_attributes(text, result.candidates),
            )
            if selected is None:
                self._log_matching("add_exact", text, result.candidates, None, "ATTRIBUTE_CONFLICT")
                offer = self._strength_not_listed(
                    state, result.candidates, text, quantity, unit, language
                ) or self._listed_strengths_draft(state, result.candidates, text, quantity, unit, language)
                return offer or self._not_found_draft(state, language)
            self._log_matching("add_exact", text, result.candidates, selected, "STRICT_MATCH")
            # A medicine already in the order said again with a new count: the
            # count is set, never silently added ("और" adds).
            return (quantity and unit and self._restated_count(voice, state, selected, quantity, unit, text, language)
                    or self._add_candidate(voice, state, selected, quantity, unit, language))
        if result.status == "CLARIFICATION_REQUIRED":
            selected = self._select_candidate_from_strength(
                result.candidates, text
            ) or self._select_variant_by_words(result.candidates, text, unit)
            if selected is not None:
                self._log_matching("add_variant", text, result.candidates, selected, "STRICT_MATCH")
                return (quantity and unit and self._restated_count(voice, state, selected, quantity, unit, text, language)
                        or self._add_candidate(voice, state, selected, quantity, unit, language))
            spoken_form = self._selection_attributes(text, result.candidates)
            if spoken_form.strengths and not any(strictly_matches(c, spoken_form) for c in result.candidates):
                listed = self._listed_strengths_draft(state, result.candidates, text, quantity, unit, language)
                if listed is not None:
                    self._log_matching("add_variant", text, result.candidates, None, "ATTRIBUTE_CONFLICT")
                    return listed
            self._log_matching("add_variant", text, result.candidates, None, "CLARIFICATION_REQUIRED")
            if spoken_form.formulations and not spoken_form.strengths:
                fitting = [c for c in result.candidates if strictly_matches(c, spoken_form)]
                if 1 < len(fitting) < len(result.candidates):
                    result = result.model_copy(update={"candidates": fitting})
            if not spoken_form.strengths and not self._families(text):
                result = result.model_copy(update={"candidates": self._narrow_by_pack(result.candidates, unit)})
            state.pending = VoicePendingState(
                kind="candidate",
                candidates=result.candidates,
                quantity=quantity,
                unit=unit,
                requested_text=query,
                match_status="CLARIFICATION_REQUIRED",
            )
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                candidates=result.candidates,
                assistant_text=self._candidate_prompt(
                    result.candidates, language, fuzzy=False
                ),
            )

        if result.candidates:
            # "अटोरवा कोरबा गोल्ड 20": a variant word said keeps only that
            # variant's lines (ATORVA GOLD 20 is offered, never ATORVA 20).
            result = result.model_copy(update={"candidates": self._keep_said_variant(result.candidates, text)})
            spoken = self._selection_attributes(text, result.candidates)
            if spoken.strengths and not mentioned:
                # Live call: "इरोम ₹500 के पांच पत्ते" was offered CREMA ANO 20GM.
                # A near name whose own strength contradicts the spoken one is
                # another medicine.
                kept = [c for c in result.candidates
                        if strictly_matches(c, spoken) or not description_strength_tokens(
                            f"{c.medicine_name} {c.description or ''}")]
                if not kept:
                    # Live call 2026-12-09: "आर्ट्रोफेट 10" scored only ATORFIT 5
                    # (the name alone); ATORFIT 10 is the same brand at the
                    # spoken strength, so it is offered as a yes/no question.
                    kept = [c for c in self.matching.same_brand(result.candidates) if strictly_matches(c, spoken)]
                if not kept:
                    return self._unclear_name_draft(language)
                result = result.model_copy(update={"candidates": kept})
            strict_candidates = [
                candidate for candidate in result.candidates
                if strictly_matches(candidate, spoken)
            ]
            name_heard = (
                bool(mentioned)
                and bool(strict_candidates)
                and len(
                    {normalize_text(c.medicine_name) for c in result.candidates}
                ) == 1
            )
            if name_heard and (spoken.strengths or spoken.formulations) and len(strict_candidates) == 1:
                # "brufin car so chahiye" (चार सौ): the name and a strength that
                # fits exactly one variant.
                selected = strict_candidates[0]
                self._log_matching("add_fuzzy", text, result.candidates, selected, "STRICT_MATCH")
                return self._add_candidate(
                    voice, state, selected, quantity, unit, language
                )
            if name_heard and spoken.formulations and not spoken.strengths and 1 < len(strict_candidates) < len(result.candidates):
                result = result.model_copy(update={"candidates": strict_candidates})
            if name_heard and len(result.candidates) > 1:
                one = self._select_variant_by_words(strict_candidates, text, unit)
                if one is not None:
                    # "Limsi Zinc के दो पत्ते" / "Livo Set सिरप एक बोतल".
                    self._log_matching("add_fuzzy", text, result.candidates, one, "STRICT_MATCH")
                    return self._add_candidate(voice, state, one, quantity, unit, language)
            if name_heard and not spoken.strengths and len(result.candidates) > 1 and not self._families(text):
                narrowed_packs = self._narrow_by_pack(result.candidates, unit)
                if len(narrowed_packs) == 1:
                    self._log_matching("add_fuzzy", text, result.candidates, narrowed_packs[0], "STRICT_MATCH")
                    return self._add_candidate(voice, state, narrowed_packs[0], quantity, unit, language)
                result = result.model_copy(update={"candidates": narrowed_packs})
                strict_candidates = [c for c in strict_candidates if c in narrowed_packs] or strict_candidates
            if name_heard and len(result.candidates) == 1:
                selected = strict_candidates[0]
                self._log_matching("add_fuzzy", text, result.candidates, selected, "STRICT_MATCH")
                return self._add_candidate(
                    voice, state, selected, quantity, unit, language
                )
            heard_names = list(dict.fromkeys(c.medicine_name for c in result.candidates))
            separate = self._strength_apart_from_names(text, result.candidates) if mentioned else None
            if mentioned and len(heard_names) > 1 and separate is not None:
                # Live call: "brufan 200 MG CEROM" (CEROM from Whisper's hint);
                # 200 MG fits only BRUFEN 200MG, so there is nothing to ask.
                selected = separate
                self._log_matching("add_fuzzy", text, result.candidates, selected, "STRICT_MATCH")
                return self._add_candidate(
                    voice, state, selected, quantity, unit, language
                )
            if mentioned and len(heard_names) > 1:
                # Live call: "brufan, dolo650, cainu650". Whisper often adds a
                # name from its hint, so ask which one by name instead of
                # listing every variant of both and asking for the full name.
                self._log_matching("add_fuzzy", text, result.candidates, None, "NAMES_HEARD")
                state.pending = VoicePendingState(
                    kind="candidate",
                    candidates=result.candidates,
                    quantity=quantity,
                    unit=unit,
                    requested_text=query,
                    match_status="NAMES_HEARD",
                )
                return TurnDraft(
                    intent=VoiceIntent.ADD_ITEM,
                    language=language,
                    candidates=result.candidates,
                    assistant_text=self._which_medicine_prompt(heard_names, language),
                )
            if not name_heard and len(heard_names) == 1:
                # "Pantosif के दो पत्ते" / "मोटेयर 10 एमजी": the name was only
                # nearly heard. Say the listed name and ask, like a pharmacist:
                # "क्या आपको MONTAIR 10MG की 2 स्ट्रिप चाहिए?" Nothing is added
                # without the caller's yes.
                narrowed = (
                    [c for c in result.candidates if strictly_matches(c, spoken)]
                    if spoken.strengths else list(result.candidates)
                )
                if len(narrowed) > 1:
                    one = self._select_variant_by_words(narrowed, text, unit)
                    narrowed = [one] if one is not None else narrowed
                if len(narrowed) > 1 and unit in (OrderUnit.STRIP, OrderUnit.TABLET, OrderUnit.BOTTLE) and not self._families(text):
                    wanted = OrderUnit.BOTTLE if unit == OrderUnit.BOTTLE else OrderUnit.STRIP
                    packs = [c for c in narrowed if default_unit_for(c.description) == wanted]
                    narrowed = packs or narrowed
                if len(narrowed) == 1 and self._clear_direct_add(query, text, narrowed[0], quantity, unit):
                    # Name, strength, count and pack all clear: add it now, no
                    # yes/no per item. The read-back before confirming covers it.
                    self._log_matching("add_fuzzy", text, result.candidates, narrowed[0], "DIRECT_ADD")
                    return (self._restated_count(voice, state, narrowed[0], quantity, unit, text, language)
                            or self._add_candidate(voice, state, narrowed[0], quantity, unit, language))
                if len(narrowed) == 1:
                    self._log_matching("add_fuzzy", text, result.candidates, None, "STRENGTH_GUESS")
                    state.pending = VoicePendingState(
                        kind="candidate",
                        candidates=narrowed,
                        quantity=quantity,
                        unit=unit,
                        requested_text=query,
                        match_status="STRENGTH_GUESS",
                    )
                    return TurnDraft(
                        intent=VoiceIntent.ADD_ITEM,
                        language=language,
                        candidates=narrowed,
                        assistant_text=self._strength_guess_question(state.pending, language),
                    )
            one = self._one_by_form_and_words(result.candidates, text) if len(heard_names) > 1 else None
            if one is not None and (not spoken.strengths or strictly_matches(one, spoken)):
                # Live call: "क्रेमाफाइन फ्रेश टैबलेट" sounds like CREMAFFIN and
                # CREMAFINE; only CREMAFINE FRESH TAB is a tablet with "fresh".
                # The names differ, so it is offered, never added unasked.
                self._log_matching("add_fuzzy", text, result.candidates, None, "STRENGTH_GUESS")
                state.pending = VoicePendingState(
                    kind="candidate", candidates=[one], quantity=quantity, unit=unit,
                    requested_text=query, match_status="STRENGTH_GUESS",
                )
                return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language, candidates=[one],
                                 assistant_text=self._strength_guess_question(state.pending, language))
            family = None if spoken.strengths else self._brand_family(result.candidates)
            if family is not None:
                # Live call 2026-12-10: "एम्लोडेक" was offered 3 of its 6 lines, so
                # the caller could not pick AMLODAC-CH or AT. The whole family is
                # read out, short, and a pick by letters ("सी एच वाली") works.
                self._log_matching("add_family", text, family, None, "CLARIFICATION_REQUIRED")
                state.pending = VoicePendingState(
                    kind="candidate", candidates=family, quantity=quantity, unit=unit,
                    requested_text=query, match_status="CLARIFICATION_REQUIRED",
                    prompt=self._family_prompt(family, language),
                )
                return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language, candidates=family,
                                 assistant_text=state.pending.prompt)
            self._log_matching("add_fuzzy", text, result.candidates, None, "CLARIFICATION_REQUIRED")
            state.pending = VoicePendingState(
                kind="candidate",
                candidates=result.candidates,
                quantity=quantity,
                unit=unit,
                requested_text=query,
                match_status="NAME_HEARD" if name_heard else "NOT_FOUND",
            )
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                candidates=result.candidates,
                assistant_text=self._candidate_prompt(
                    result.candidates, language, fuzzy=not name_heard
                ),
            )
        self._log_matching("add", text, [], None, "NOT_FOUND")
        offer = self._strength_not_listed(
            state, mentioned, text, quantity, unit, language
        ) or self._listed_strengths_draft(state, mentioned, text, quantity, unit, language)
        if offer is None and not mentioned:
            # Live Exotel call 13:38: "दोनों 650 के 4 पत्ते" (DOLO 650 misheard).
            # A strength only one listed medicine has is offered as a yes/no.
            limit = self.settings.max_order_item_quantity
            values = {w for w in normalize_text(normalize_spoken_strengths(text)).split() if w.isdigit() and int(w) > limit}
            if len(values) == 1:
                value = next(iter(values))
                owners = {normalize_text(c.medicine_name) for c in self._strength_candidates(value)}
                if len(owners) == 1 and self._name_could_be(text, next(iter(owners))):
                    return self._offer_by_strength(voice, state, value, language, quantity, unit, ask_first=True)
        return offer or self._not_found_draft(state, language)

    def _name_could_be(self, text: str, owner: str) -> bool:
        """The words said besides strength and count either are no name at all
        ("दो, 650 के दो पत्ते") or sound like the owner ("दोनो 650" for DOLO
        650). "स्विच एक्स आर 400" is another medicine, never BRUFEN 400."""
        from app.services.matching_service import _score_text
        _, _, remaining = extract_quantity_unit(text)
        words = [w for w in clean_medicine_query(remaining).split()
                 if not any(ch.isdigit() for ch in w)
                 and not re.fullmatch(self._COUNT_WORD, w, re.IGNORECASE)
                 and normalize_text(w) not in self._LIST_FILLER_WORDS | self._LEAD_IN_WORDS]
        if not words:
            return True
        letters = " ".join(w for w in owner.split() if not any(ch.isdigit() for ch in w))
        return _score_text(" ".join(words), {letters or owner}) >= 0.5

    def _add_candidate(
        self,
        voice: VoiceSession,
        state: VoiceState,
        candidate: MedicineMatchCandidate,
        quantity: int | None,
        unit: OrderUnit | None,
        language: str,
    ) -> TurnDraft:
        draft = self._add_candidate_once(voice, state, candidate, quantity, unit, language)
        if any(item.medicine_id == candidate.medicine_id for item in voice.order_session.items):
            # Live call 2026-12-10: SAFI 100ML was added after a yes/no, then
            # "SAFI 100ML, 200ML या 500ML?" was asked again. A parked question
            # offering only this brand's variants, this one included, is
            # answered. Mixed questions (AT / 10 / 5) stay: nothing is dropped.
            key = brand_key(candidate.medicine_name)
            state.open = [
                o for o in state.open
                if not (any(c.medicine_id == candidate.medicine_id for c in o.candidates)
                        and all(brand_key(c.medicine_name) == key for c in o.candidates)
                        # Live call 2026-12-11: "ANAFORTAN सिरप ..., ANAFORTAN टैब":
                        # adding the tablet never answers the syrup's question.
                        and not (self._families(o.requested_text or "")
                                 and not self._families(o.requested_text or "") & self._form_of(candidate)))
            ]
        return draft

    def _add_candidate_once(
        self,
        voice: VoiceSession,
        state: VoiceState,
        candidate: MedicineMatchCandidate,
        quantity: int | None,
        unit: OrderUnit | None,
        language: str,
    ) -> TurnDraft:
        allowed = allowed_units(candidate.medicine_name, candidate.description)
        if unit is not None and allowed is not None and unit not in allowed:
            # One rule for every pack (pack_rules.allowed_units): a syrup said
            # in पत्ते, an eye drop or a tablet in डिब्बे, a balm in पत्ते. The
            # unit is never changed silently and the caller's count is not
            # kept: the caller is told the right pack and asked the count again.
            return self._wrong_pack_question(candidate, unit, language, state=state)
        if quantity is not None and unit is None:
            # "दो" for a 15'S tablet pack means two strips. The reply reads the
            # unit back and the order still needs an explicit confirmation.
            unit = default_unit_for(candidate.description)
        if quantity is None or unit is None:
            state.pending = VoicePendingState(
                kind="quantity",
                medicine_id=candidate.medicine_id,
                medicine_name=candidate.medicine_name,
                description=candidate.description,
                quantity=quantity,
                unit=unit,
            )
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                assistant_text=self._quantity_prompt(
                    candidate, quantity, unit, language
                ),
            )

        same = next((i for i in voice.order_session.items if i.medicine_id == candidate.medicine_id
                     and i.quantity == quantity and i.unit == unit.value), None)
        if same is not None:
            # Live Exotel call 13:38: the caller said DOLO 650 x4 again and the
            # order got 8. The same item and count again is a repeat.
            state.pending = None
            label = spoken_name(candidate)
            unit_word = UNIT_LABELS_HI.get(unit, "") if language == "hi" else unit.value.lower()
            # Live call 2026-12-09 (long_b, turn 11): the CREMAFFIN choice was
            # open when CREMAFINE FRESH was said again; the choice is asked
            # next, never dropped.
            choice = next((o for o in state.open
                           if o.kind == "candidate" and o.match_status != "STRENGTH_GUESS"), None)
            resumed = None
            if choice is not None:
                # Asked now and left in the open list, as when the choice is
                # asked again directly; the later question order stays the same.
                resumed = state.pending = choice.model_copy(update={"retries": 0})
            then_hi = " अब " + self._deferred_question(resumed, "hi") if resumed is not None else ""
            then_en = " Next: " + self._deferred_question(resumed, "en") if resumed is not None else ""
            return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language, assistant_text=_text(
                f"{label} की {quantity} {unit_word} पहले से ऑर्डर में है, दोबारा नहीं जोड़ी।" + then_hi,
                f"{label}, {quantity} {unit_word}, is already in the order; not added again." + then_en, language))
        # A new count for an item already in the order is added to it (owner's
        # decision 2026-12-11). Live call 2026-12-10: BRUFEN 400 x3 grew to 8
        # while the caller heard only "2 जोड़ दी", so the reply now says the
        # new total. The same count said again is a repeat (above).
        earlier = next((i for i in voice.order_session.items if i.medicine_id == candidate.medicine_id
                        and i.unit == unit.value), None)
        previous = earlier.quantity if earlier is not None else None
        try:
            order_session = self.orders.add_item(
                voice.order_session.session_id,
                OrderItemAdd(
                    medicine_id=candidate.medicine_id,
                    quantity=quantity,
                    unit=unit,
                ),
            )
        except OrderError as exc:
            if exc.status_code == 422:
                # The catalogue sells it in another pack ("15'S" tablets asked
                # in boxes): ask the count in that pack. Nothing is added.
                return self._wrong_pack_question(candidate, unit, language, state=state)
            state.pending = VoicePendingState(
                kind="quantity",
                medicine_id=candidate.medicine_id,
                medicine_name=candidate.medicine_name,
                description=candidate.description,
                quantity=None,
                unit=None,
            )
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                assistant_text=_text(
                    "मात्रा 1 से 100 के बीच होनी चाहिए। कृपया मात्रा दोबारा बताएं।",
                    "Quantity must be between 1 and 100. Please say the quantity again.",
                    language,
                ),
            )
        state.pending = None
        state.summary_digest = None
        state.last_item_id = self._find_added_item_id(
            order_session, candidate.medicine_id, unit
        )
        summary = self._safe_summary_from_session(
            order_session, language
        )
        label = spoken_name(candidate)
        # Live call: BRUFEN 200 was chosen, then "DOLO 650" was said before
        # BRUFEN's quantity. Once DOLO is added, ask about BRUFEN again.
        state.deferred = [d for d in state.deferred if d.medicine_id != candidate.medicine_id]
        # Live call 2026-12-09: AMLODAC 5 was said twice in one list; after it
        # was added the other question about it was still asked. Drop it.
        state.open = [o for o in state.open if self._one_medicine(o) != candidate.medicine_id]
        resumed = self._resume_deferred(state)
        next_hi = _COLLECT_NEXT_HI
        next_en = _COLLECT_NEXT_EN
        if resumed is not None:
            next_hi = "अब " + self._deferred_question(resumed, "hi")
            next_en = "Next: " + self._deferred_question(resumed, "en")
        if previous is not None:
            unit_word = _unit_label(unit, language)
            return TurnDraft(intent=VoiceIntent.UPDATE_ITEM, language=language, assistant_text=_text(
                f"ठीक है, {label} की {quantity} {unit_word} और जोड़ दी, अब कुल {previous + quantity} {unit_word}। " + next_hi,
                f"Okay, added {quantity} more {unit_word} of {label}, {previous + quantity} {unit_word} in all. " + next_en,
                language), order_summary=summary)
        return TurnDraft(
            intent=VoiceIntent.ADD_ITEM,
            language=language,
            assistant_text=_text(
                f"ठीक है, {label} की "
                f"{quantity} {_unit_label(unit, language)} जोड़ दी। "
                f"ऑर्डर में अभी {summary.line_item_count} आइटम हैं। "
                + next_hi,
                f"Added {quantity} {_unit_label(unit, language)} of "
                f"{label}. "
                f"The draft now has {summary.line_item_count} line item(s). "
                + next_en,
                language,
            ),
            order_summary=summary,
        )

    # The pack a wrong unit is corrected to, when the description names none.
    _PACK_ORDER = (OrderUnit.STRIP, OrderUnit.BOTTLE, OrderUnit.UNIT, OrderUnit.BOX, OrderUnit.TABLET)
    _RIGHT_PACK_HI = {OrderUnit.STRIP: ("स्ट्रिप", "कितनी"), OrderUnit.BOTTLE: ("बोतल", "कितनी"),
                      OrderUnit.BOX: ("डिब्बे", "कितने"), OrderUnit.UNIT: ("पीस", "कितने"),
                      OrderUnit.TABLET: ("गोली", "कितनी")}
    _SAID_PACK_HI = {OrderUnit.STRIP: "पत्ते", OrderUnit.BOX: "डिब्बे", OrderUnit.BOTTLE: "बोतल",
                     OrderUnit.TABLET: "गोली", OrderUnit.UNIT: "पीस"}
    _PACK_EN = {OrderUnit.STRIP: "strips", OrderUnit.BOX: "boxes", OrderUnit.BOTTLE: "bottles",
                OrderUnit.TABLET: "tablets", OrderUnit.UNIT: "pieces"}

    def _wrong_pack_question(self, candidate, said_unit: OrderUnit, language: str, *, state) -> TurnDraft:
        """"DOLO 650 डिब्बे में नहीं आती, स्ट्रिप में आती है। कितनी स्ट्रिप चाहिए?"

        Nothing is added; the count is asked again in the right pack (the
        caller's number is not kept, it may have meant another pack).
        """
        allowed = allowed_units(candidate.medicine_name, candidate.description) or frozenset()
        natural = default_unit_for(candidate.description)
        right = natural if natural in allowed else next((u for u in self._PACK_ORDER if u in allowed), None)
        said_unit = OrderUnit(said_unit)
        state.pending = VoicePendingState(
            kind="quantity", medicine_id=candidate.medicine_id,
            medicine_name=candidate.medicine_name, description=candidate.description,
            quantity=None, unit=right,
        )
        logger.info("voice.unit.wrong_pack medicine_id=%s said=%s asked=%s", candidate.medicine_id,
                    said_unit.value, right.value if right else "-")
        name = spoken_name(candidate)
        said_hi, said_en = self._SAID_PACK_HI[said_unit], self._PACK_EN[said_unit]
        if right is None:
            return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language, assistant_text=_text(
                f"{name} {said_hi} में नहीं आती। कितनी चाहिए?",
                f"{name} does not come in {said_en}. How many?", language))
        label, how_many = self._RIGHT_PACK_HI[right]
        return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language, assistant_text=_text(
            f"{name} {said_hi} में नहीं आती, {label} में आती है। {how_many} {label} चाहिए?",
            f"{name} does not come in {said_en}, it comes in {self._PACK_EN[right]}. "
            f"How many {self._PACK_EN[right]}?", language))

    def _mark_chosen(self, state, options: int) -> None:
        if options > 1 and state.pending is not None and state.pending.kind == "quantity":
            state.pending = state.pending.model_copy(update={"chosen": True})

    # Only these open a go-ahead; "कन्फर्म कर दूं" alone is a question.
    _YES_WORDS = frozenset(normalize_text(w) for w in ("हाँ", "हां", "हा", "हाँजी", "जी", "haan", "han", "haa", "yes", "ha"))
    _VOLUME = re.compile(r"(\d+)\s*(?:ml|एम\s*एल|एमएल|मिली)(?!\w)", re.IGNORECASE)
    _FORM_WORDS = {
        "SUSP": ("सस्पेंशन", "सस्पेंसन", "suspension", "susp"),
        "DROPS": ("ड्रॉप्स", "ड्रॉप", "ड्राप्स", "ड्रॉप्स", "drops", "drop"),
        "SYP": ("सिरप", "syrup", "syp"),
        "INJ": ("इंजेक्शन", "injection", "inj"),
        "TAB": ("टैबलेट", "टेबलेट", "tablet", "tab", "गोली"),
        "BALM": ("बाम", "बॉम", "balm"),
        "OIL": ("ऑयल", "आयल", "ऑइल", "तेल", "oil"),
        "CAP": ("कैप्सूल", "कैपसूल", "capsule", "cap"),
    }

    def _without_volume(self, text: str) -> str:
        return self._VOLUME.sub(" ", text)

    def _narrow_by_form_and_size(self, candidates, text: str):
        """Variants that fit the form ("सस्पेंशन") and size ("60 ml") the caller said."""
        spoken = text.lower()
        forms = {form for form, words in self._FORM_WORDS.items()
                 if any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", spoken) for w in words)}
        sizes = {f"{value}ML" for value in self._VOLUME.findall(spoken)}
        if not forms and not sizes:
            return None
        keep = []
        for candidate in candidates:
            words = f"{candidate.medicine_name} {candidate.description or ''}".upper()
            compact = words.replace(" ", "")
            if forms and not any(re.search(rf"\b{form}\b", words) for form in forms):
                continue
            if sizes and not any(size in compact for size in sizes):
                continue
            keep.append(candidate)
        return keep if keep and len(keep) < len(candidates) else None

    def _skips_named_pending(self, text: str, pending) -> bool:
        """"brufen छोड़ दो" while BRUFEN is asked: a skip that names the asked
        medicine. Any other name is a new request, never a skip."""
        if not getattr(pending, "candidates", None):
            return False
        normalized = normalize_text(text)
        if not _SKIP_PATTERN.search(normalized):
            return False
        rest = _SKIP_PATTERN.sub(" ", normalized).strip()
        if not rest:
            return False
        found = self.matching.search(rest).candidates or self.matching.suggestions_from_utterance(rest)
        asked = {normalize_text(c.medicine_name) for c in pending.candidates}
        return bool(found) and {normalize_text(c.medicine_name) for c in found} <= asked

    _SELECTION_FILLER = frozenset(normalize_text(w) for w in (
        "वाली", "वाला", "वाले", "वाल", "option", "ऑप्शन", "नंबर", "number", "no", "विकल्प", "जोड़ो", "जोड़",
        "जोड़िए", "जोड़", "दीजिए", "दो", "दे", "कर", "करो", "दवाई", "दवा", "है", "हैं", "वो", "वह", "ये", "यह",
        "जी", "please", "प्लीज", "add", "karo", "wali", "wala", "one", "the", "ही", "मुझे", "चाहिए",
    ))

    def _selection_only(self, text: str) -> int | None:
        """The option position when the utterance only picks an option:
        "पहली वाली", "3", "3, तीसरी वाली के 5 पत्ते जोड़ो", "option 2 ke 5 patte".
        A number and an ordinal for the same position are one pick; two
        different positions give 0 (ask, never guess). None: not a pick
        (a name, a strength or anything else was said)."""
        rest = re.sub(
            rf"(?<!\S)(?:(?:के|की|ke|ki)\s+)?(?:\d+|{self._COUNT_WORD})\s+{self._PACK_WORD}(?!\S)",
            " ", text, flags=re.IGNORECASE)
        positions: list[int] = []
        for token in normalize_text(rest).split():
            if token in ORDINAL_WORDS:
                positions.append(ORDINAL_WORDS[token])
            elif token.isdigit() and 0 < int(token) <= 9:
                positions.append(int(token))
            elif token in self._SELECTION_FILLER or token in ("के", "की", "ke", "ki"):
                continue
            else:
                return None
        if not positions:
            return None
        return positions[0] if len(set(positions)) == 1 else 0

    def _selection_rest(self, text: str) -> str:
        """The utterance without its option reference: the count stays."""
        words = [w for w in text.replace(",", " ").split()
                 if not (normalize_text(w) in ORDINAL_WORDS or (w.isdigit() and int(w) <= 9 and not re.search(
                     rf"{re.escape(w)}\s+{self._PACK_WORD}", text, re.IGNORECASE)))]
        return " ".join(words)

    _OPTION_NUMBER = re.compile(r"(?<!\S)(?:option|ऑप्शन|number|नंबर|विकल्प)\s+(\d)(?!\d)", re.IGNORECASE)
    _OPTION_FILLER = frozenset({"नंबर", "number", "no", "वाला", "वाली", "वाले", "option", "ऑप्शन", "जी", "ji"})

    @classmethod
    def _numbered_pick(cls, text: str, pending):
        """A reply that is only an option number ("1", "दो", "नंबर 2") picks that option.

        Not when the number could be a strength ("5" for ATORFIT 5 / 10 / 20).
        With NAMES_HEARD the options were the distinct names; a name with
        more than one product is not picked.
        """
        words = [w for w in normalize_text(text).split() if w not in cls._OPTION_FILLER]
        if len(words) != 1:
            return None
        word = words[0]
        number = int(word) if word.isdigit() else ORDINAL_WORDS.get(word) or QUANTITY_WORDS.get(word)
        if not number:
            return None
        names = " ".join(f"{c.medicine_name} {c.description}" for c in pending.candidates)
        if re.search(rf"(?<!\d){number}(?!\d)", names):
            return None
        options = pending.candidates
        if pending.match_status in ("NAMES_HEARD", "STRENGTH_GUESS"):
            unique = list(dict.fromkeys(c.medicine_name for c in pending.candidates))
            if not 1 <= number <= len(unique):
                return None
            same = [c for c in pending.candidates if c.medicine_name == unique[number - 1]]
            return same[0] if len(same) == 1 else None
        return options[number - 1] if 1 <= number <= len(options) else None

    _DONE_WORDS = {"बस", "bas", "bus", "इतना", "itna", "itnahi", "पूरा", "pura", "done", "enough", "all",
                   "nothing", "hogaya", "होगया", "कुछ", "kuch", "kuchh"}

    def _only_no(self, text: str) -> bool:
        """"नहीं" / "नहीं चाहिए" with no word saying the order is done."""
        return is_plain_negative(text) or (
            is_nothing_more(text) and not set(normalize_text(text).split()) & self._DONE_WORDS)

    def _collecting_turn(self, voice, state, text: str, asked_done: bool, language: str) -> TurnDraft | str | None:
        """The shared order-collecting policy, before any other rule.

        * "हो गया" / "ऑर्डर पूरा" / "that's all": the order is complete. It
          goes on as "बस": open items are named, then one read-back.
        * A plain "हाँ" while collecting (nothing asked, no read-back yet) is
          not a confirmation. It ends the order only when it answers "क्या
          ऑर्डर पूरा हो गया?"; otherwise that question is asked once.
        """
        if voice.status != ACTIVE:
            return None
        if is_done_request(text) and not is_nothing_more(text):
            return "बस"
        if state.pending is not None and self._only_no(text) and not is_plain_negative(text):
            # "नहीं चाहिए" to an open question skips that item only, like "नहीं";
            # it is not the end of the order (it read the order back).
            return "नहीं"
        if (state.pending is None and (state.open or state.deferred) and voice.order_session.items
                and (self._only_no(text) or is_skip_request(text))):
            # "छोड़ दो" / "नहीं चाहिए" after "not in our list" while another
            # question is parked: that unclear item is left out and the parked
            # question is asked now (replay of the 2026-12-09 call: it read the
            # order back, and "छोड़ दो" got "not in our list" three times).
            resumed = self._resume_deferred(state)
            if resumed is not None:
                return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language, assistant_text=_text(
                    "ठीक है। अब " + self._deferred_question(resumed, "hi"),
                    "Okay. Next: " + self._deferred_question(resumed, "en"), language))
        if state.summary_digest is not None and state.pending is None:
            # "नहीं, सफी 100 एमएल की 2 बोतल भी" after the read-back: a new
            # medicine, not a change to one in the order. It is added (which
            # clears the read-back) and the order is read back again later.
            first, _, rest = text.strip().partition(" ")
            in_cart = {brand_key(item.medicine.medicine_name) for item in voice.order_session.items}
            if (normalize_text(first).strip(",।") in self._NEGATION and rest.strip()
                    and self.matching.brands_in_utterance(rest) - in_cart):
                return rest.strip(" ,।")
        if (state.pending is not None and voice.order_session.items and sounds_like_confirm(text)
                and normalize_text(text) != "ऑर्डर कन्फर्म कर दो"):
            # "हाँ, कन्फर्म करो" while a choice is still open: the caller is done.
            # The confirm path names the open item as not added and reads the
            # order back; read as a "हाँ" it asked the same choice in a loop.
            return "ऑर्डर कन्फर्म कर दो"
        if (state.pending is None and state.summary_digest is None and voice.order_session.items
                and not (state.open or state.deferred or state.queued)
                and (is_plain_affirmative(text) or self._only_no(text)) and not sounds_like_confirm(text)):
            # A bare "नहीं" is not "nothing more" either: that reading answered
            # the old "और कोई दवा चाहिए?", which is no longer asked (replay of
            # the 2026-12-09 call: "नहीं" after "not in our list" read back).
            current = self.orders.get_summary(voice.order_session.session_id)
            if state.read_back_digest is not None and current.summary_digest == state.read_back_digest:
                return None  # the caller has heard this exact order: the read-back rules decide
            if asked_done:
                if self._only_no(text):
                    return TurnDraft(intent=VoiceIntent.UNKNOWN, language=language,
                                     assistant_text=_text("ठीक है। " + _COLLECT_NEXT_HI, "Okay. " + _COLLECT_NEXT_EN, language))
                return "बस"
            state.completion_asked = True
            summary = self._safe_summary(current, language)
            return TurnDraft(intent=VoiceIntent.UNKNOWN, language=language, order_summary=summary, assistant_text=_text(
                "जी। क्या ऑर्डर पूरा हो गया? हो गया तो 'हाँ' बोलिए, नहीं तो अगली दवा बताइए।",
                "Okay. Is the order complete? Say yes, or tell me the next medicine.", language))
        return None

    _PICK_CUES = {"वाली", "वाला", "वाले", "wala", "wali", "wale", "option", "ऑप्शन", "नंबर", "number", "विकल्प"}
    _NEGATION = {"नहीं", "नही", "ना", "न", "नो", "no", "nahi", "nahin", "mat", "मत"}
    _YES_CUES = _AFFIRMATIVE_WORDS | {"वही", "यही", "वो", "सही", "चाहिए", "दीजिए", "दे", "दो", "भेज", "भेजो",
                                      "ठीक", "ok", "okay", "ओके", "जी", "ji", "wahi", "yahi", "sahi", "chahiye"}
    _READER_UNIT_WORDS = {"STRIP": "पत्ते", "BOTTLE": "बोतल", "BOX": "डिब्बे"}

    def _reader(self):
        if self._turn_reader is None and self.settings.voice_turn_reader != "off":
            self._turn_reader = build_turn_reader(self.settings)
        return self._turn_reader

    def _read_open_answer(self, voice, state, text: str, language: str) -> TurnDraft | str | None:
        """An answer to the open choice that the word lists do not cover.

        Sarvam's chat model classifies it; this code checks the answer against
        the caller's own words and then acts through the normal paths. Returns
        a finished turn (an option picked), a plain answer for the rules ("हाँ",
        "नहीं", "छोड़ दो", "फिर से बताइए"), or None to leave the turn as it is.
        """
        pending = state.pending
        if (pending is None or pending.kind != "candidate" or not pending.candidates
                or is_plain_affirmative(text) or is_plain_negative(text) or is_skip_request(text)
                or sounds_like_confirm(text) or self._selection_only(text) is not None
                or self._reader() is None):
            return None
        names = {c.medicine_name for c in pending.candidates}
        if self._names_another_medicine(text, names) is not None or (
                self.matching.brands_in_utterance(text) - {brand_key(n) for n in names}):
            return None  # another medicine named: the rules park this question
        labels = [f"{c.medicine_name} {c.description}".strip() for c in pending.candidates]
        reading = self._turn_reader.read(pending.prompt or self._pending_question(pending, language), labels, text)
        if reading is None:
            return None
        words = normalize_text(text).split()
        single = len(pending.candidates) == 1
        if reading.intent == "PICK" and single or reading.intent == "YES" and single:
            # A yes to "क्या आपको X चाहिए?" adds a guessed medicine: only with a
            # yes-type word in it ("वही वाली दे दो") and never a "no" word. A
            # live replay read "O." as a yes.
            if self._NEGATION & set(words) or not (set(words) & self._YES_CUES):
                return None
            return "हाँ"
        if reading.intent == "PICK":
            option, label = reading.option, labels[reading.option - 1]
            others = set().union(*(set(normalize_text(l).split()) for i, l in enumerate(labels) if i != option - 1))
            own = set(normalize_text(label).split()) - others
            if not any(w in ORDINAL_WORDS or w in QUANTITY_WORDS or w.isdigit() or w in self._PICK_CUES or w in own
                       for w in words):
                return None  # nothing the caller said points at an option
            # The count: the model's if the caller said it, else the one the
            # rules read with a unit word ("तीन पत्ता"). Never a number from the
            # option's own label (SAFI 100ML) and never the option number itself
            # unless a unit follows it. None: the quantity question is asked.
            said_qty, said_unit, _ = extract_quantity_unit(text)

            def counted(qty) -> bool:
                if qty is None or str(qty) in re.findall(r"\d+", label):
                    return False
                if not (str(qty) in words or any(QUANTITY_WORDS.get(w) == qty for w in words)):
                    return False
                return qty != option or bool(re.search(
                    rf"(?<!\d){qty}\s*(?:के\s*|की\s*)?(?:पत्त|बोतल|डिब्ब|स्ट्रिप|strip|patt|bottle|box|dabb)", text))

            qty = reading.qty if counted(reading.qty) else (
                said_qty if said_unit is not None and counted(said_qty) else None)
            # The caller's own unit word wins ("पांच पत्ते" is strips even when
            # the model leaves the unit out).
            unit = said_unit.value if said_unit is not None and said_qty == qty else reading.unit
            rest = f"{qty} {self._READER_UNIT_WORDS.get(unit or '', '')}".strip() if qty else ""
            return self._add_picked(voice, state, pending, pending.candidates[option - 1], rest, language)
        return {"NO": "नहीं", "SKIP": "छोड़ दो", "REPEAT": "फिर से बताइए"}.get(reading.intent)

    def _add_picked(self, voice, state, pending, candidate, text: str, language: str) -> TurnDraft:
        """A variant picked by number, form or size; the count is the caller's."""
        quantity, unit, _ = extract_quantity_unit(self._without_volume(text))
        if quantity is None:
            quantity, unit = pending.quantity, pending.unit
        natural = default_unit_for(candidate.description)
        if natural is not None and unit is not None and unit != natural and OrderUnit(unit) == OrderUnit.STRIP:
            # "केलपॉल के 4 पत्ते", then the syrup is picked: 4 bottles of it.
            unit = natural
        self._log_matching("candidate_pending", text, pending.candidates, candidate, "PICKED")
        draft = self._add_candidate(voice, state, candidate, quantity, unit, language)
        self._mark_chosen(state, len(pending.candidates))
        return draft

    def _keep_open(self, state, pending, language: str) -> None:
        """Another medicine named while a choice was open: the choice is asked
        again after it, never dropped (client call 2026-12-08: CALPOL)."""
        state.pending = None
        prompt = pending.prompt or (self._variant_question(pending.candidates, language)
                                    if pending.match_status != "STRENGTH_GUESS" else None)
        state.open = ([pending.model_copy(update={"retries": 0, "prompt": prompt})] + state.open)[:20]

    @staticmethod
    def _note_dropped(pending, draft: TurnDraft, language: str) -> TurnDraft:
        """A new request while a choice was open: the open item is said to be
        left out, never dropped silently (live call: CEROM vanished)."""
        names = list(dict.fromkeys(c.medicine_name for c in pending.candidates))
        if len(names) != 1 or names[0] in draft.assistant_text:
            return draft
        return replace(draft, assistant_text=_text(
            f"{names[0]} तय नहीं हुई थी, उसे छोड़ दिया। ", f"{names[0]} was not decided, so I left it out. ", language,
        ) + draft.assistant_text)

    def _defer(self, state, pending) -> None:
        if pending.medicine_id is None or any(
            d.medicine_id == pending.medicine_id for d in state.deferred
        ):
            return
        state.deferred = (state.deferred + [pending.model_copy(update={"retries": 0})])[-20:]

    def _resume_deferred(self, state):
        if state.pending is not None or not (state.deferred or state.open):
            return None
        # A count question comes first, then the open choices in order. A count
        # question already asked again and passed over goes behind them.
        # Replay of 2026-12-09 call b: DR ORTHO CAP's pack question was asked
        # after every new item while the caller kept dictating, and
        # THYRONORM 12.5's yes/no never got its turn.
        queue = ([(0, d) for d in state.deferred if d.resumed == 0] + [(1, o) for o in state.open]
                 + [(0, d) for d in state.deferred if d.resumed > 0])
        source, item = queue[0]
        if source == 0:
            state.deferred = [d for d in state.deferred if d is not item]
            state.pending = item.model_copy(update={"retries": 0, "chosen": True, "resumed": item.resumed + 1})
        else:
            state.open = [o for o in state.open if o is not item]
            state.pending = item.model_copy(update={"retries": 0, "resumed": item.resumed + 1})
        return state.pending

    def _deferred_question(self, pending, language: str) -> str:
        if pending.prompt:
            return pending.prompt
        if pending.kind == "candidate":
            return self._pending_question(pending, language)
        candidate = MedicineMatchCandidate(
            medicine_id=pending.medicine_id,
            medicine_name=pending.medicine_name or "",
            description=pending.description or "",
            match_type="EXACT_NAME",
        )
        return self._quantity_prompt(candidate, pending.quantity, pending.unit, language)

    def _handle_candidate_pending(
        self,
        voice: VoiceSession,
        state: VoiceState,
        text: str,
        language: str,
    ) -> TurnDraft:
        pending = state.pending
        if pending is None or not pending.candidates:
            state.pending = None
            return TurnDraft(
                intent=VoiceIntent.SELECT_CANDIDATE,
                language=language,
                assistant_text=_text(
                    "विकल्प की जानकारी उपलब्ध नहीं है। कृपया दवा का नाम दोबारा बताएं।",
                    "The choice list is no longer available. Please say the medicine name again.",
                    language,
                ),
            )

        if len(pending.candidates) == 2 and re.search(
                r"(?<!\S)(?:दोनों|दोनो|both|dono|donon|donno)(?!\S)", text, re.IGNORECASE) \
                and pending.match_status not in ("NAMES_HEARD", "STRENGTH_GUESS"):
            # Live call 2026-12-11: "दोनों चाहिए" to "ARACHITOL INJ या NANO SUGAR
            # FREE?". Both are wanted; each count is asked on its own.
            first, second = pending.candidates
            asks = [VoicePendingState(kind="quantity", medicine_id=c.medicine_id, medicine_name=c.medicine_name,
                                      description=c.description, quantity=None,
                                      unit=OrderUnit.BOX if _BOX_PACK.search(c.description or "") else None,
                                      chosen=True)
                    for c in (first, second)]
            self._defer(state, asks[1])
            state.pending = asks[0]
            return TurnDraft(intent=VoiceIntent.SELECT_CANDIDATE, language=language, assistant_text=_text(
                "ठीक है, दोनों। ", "Okay, both. ", language) + self._quantity_prompt(first, None, asks[0].unit, language))
        earlier = self._answers_open_question(state, pending, text)
        if earlier is not None:
            # Live call: CREMAFFIN syrup asked, then CREMAFINE FRESH TAB offered;
            # "मिक्स्ड फ्रूट" answers the syrup question, not the tablet one.
            # The tablet question stays and is asked next.
            question, choice = earlier
            state.open = [o for o in state.open if o is not question]
            self._keep_open(state, pending, language)
            state.pending = question
            return self._add_picked(voice, state, question, choice, text, language)
        by_variant = self._said_variant_pick(text, pending.candidates) or self._plain_strength_pick(
            text, pending.candidates)
        if by_variant is not None:
            # Live call 2026-12-11 18:45: "कोरबा गोल्ड 20 के 5 पत्ते" to the
            # ATORVA list is ATORVA GOLD 20, never ATORVA 20.
            return self._add_picked(voice, state, pending, by_variant, text, language)
        switched = self._names_another_medicine(
            text, {c.medicine_name for c in pending.candidates}
        ) or self._unclear_new_name(text, pending.candidates)
        lettered = None if switched is not None else self._variant_letters_pick(text, pending.candidates)
        if lettered is not None:
            # "सी एच वाली" / "एटी वाली" after "AMLODAC में कौन सी: 10, 5, AT, CH ...".
            return self._add_picked(voice, state, pending, lettered, text, language)
        if switched is None and not self.matching.suggestions_from_utterance(text) and not (
                self.matching.brands_in_utterance(text) - {brand_key(c.medicine_name) for c in pending.candidates}):
            # Live call 2026-12-10: "काफी 100 एम एल सिरप 5 बोतल" to "SAFI 100ML,
            # 200ML या 500ML?" lost the question. The spoken size fits exactly
            # one offered option and no other medicine is named: that option.
            by_size = self._select_candidate_from_strength(pending.candidates, text)
            if by_size is None:
                # SAFI's description names no form ("100ML"), so "सिरप" must
                # not reject it; a form the catalogue contradicts still does.
                said = self._selection_strengths(text, pending.candidates)
                said_forms = set(attributes_from_text(text).formulations)
                fits = [c for c in pending.candidates
                        if said and said & description_strength_tokens(c.description)
                        and not (said_forms and (own := set(attributes_from_text(c.description).formulations))
                                 and not said_forms & own)]
                by_size = fits[0] if len(fits) == 1 else None
            if by_size is not None:
                return self._add_picked(voice, state, pending, by_size, text, language)
        position = self._selection_only(text) if switched is None else None
        if position is not None and pending.match_status not in ("NAMES_HEARD", "STRENGTH_GUESS"):
            names = " ".join(f"{c.medicine_name} {c.description}" for c in pending.candidates)
            ordinal_said = any(t in ORDINAL_WORDS for t in normalize_text(text).split())
            bare_strength = not ordinal_said and re.search(rf"(?<!\d){position}(?!\d)", names)
            if not bare_strength:
                if not 1 <= position <= len(pending.candidates):
                    return TurnDraft(
                        intent=VoiceIntent.SELECT_CANDIDATE,
                        language=language,
                        assistant_text=_text(
                            f"1 से {len(pending.candidates)} में से कौन सा? " + (pending.prompt or self._variant_question(pending.candidates, language)),
                            f"Which one, 1 to {len(pending.candidates)}? " + (pending.prompt or self._variant_question(pending.candidates, language)),
                            language,
                        ),
                    )
                return self._add_picked(voice, state, pending, pending.candidates[position - 1],
                                        self._selection_rest(text), language)
        picked = self._numbered_pick(text, pending)
        if switched is None and picked is not None:
            # Live call 2026-12-09: "1" after "1) APDROP DM ... 2) APDROP ..." was not a pick.
            return self._add_picked(voice, state, pending, picked, text, language)
        ordinal = next((ORDINAL_WORDS[t] for t in normalize_text(text).split() if t in ORDINAL_WORDS), None)
        if (switched is None and ordinal is not None and ordinal <= len(pending.candidates)
                and pending.match_status not in ("NAMES_HEARD", "STRENGTH_GUESS")):
            # "दूसरे वाले की 4 बोतल जोड़ दीजिए": a pick from the question, with its count.
            return self._add_picked(voice, state, pending, pending.candidates[ordinal - 1], text, language)
        numbered = self._OPTION_NUMBER.search(text)
        if (switched is None and numbered is not None
                and 1 <= int(numbered.group(1)) <= len(pending.candidates)
                and pending.match_status not in ("NAMES_HEARD", "STRENGTH_GUESS")):
            # "option 2 ke 5 patte": the pick, then its count. The option
            # number is taken out so it is never read as the count.
            rest = (text[:numbered.start()] + " " + text[numbered.end():]).strip()
            return self._add_picked(voice, state, pending, pending.candidates[int(numbered.group(1)) - 1], rest, language)
        if switched is not None:
            self._keep_open(state, pending, language)
            return switched(voice, state, language)
        spoken_forms = self._families(text)
        if (spoken_forms and extract_quantity_unit(text)[0] is not None
                and not any(spoken_forms & self._form_of(c) for c in pending.candidates)):
            # Live call: CREMAFFIN syrup asked, then "क्रेमाफाइन फ्रेश टैबलेट 5
            # पत्ते". None of the syrups is a tablet: a new request, not the
            # answer. The syrup question stays open and is asked afterwards.
            parsed_new = self._parse_intent(text, language, None)
            if parsed_new.medicine_query:
                self._keep_open(state, pending, language)
                state.pending = None
                return self._handle_add(voice, state, parsed_new, text, language)

        parsed_new = self._parse_intent(text, language, None)
        if (
            self._explicit_add_request(text)
            and parsed_new.medicine_query
            and not any(
                self._mentions_candidate_name(text, candidate)
                for candidate in pending.candidates
            )
        ):
            self._keep_open(state, pending, language)
            return self._handle_add(voice, state, parsed_new, text, language)

        by_words =self._select_variant_by_words(pending.candidates, text, extract_quantity_unit(text)[1])
        if by_words is not None:
            quantity, unit, _ = extract_quantity_unit(self._without_medicine_name(text, by_words))
            self._log_matching("candidate_pending", text, pending.candidates, by_words, "STRICT_MATCH")
            draft = self._add_candidate(voice, state, by_words, quantity or pending.quantity,
                                        (unit if quantity else None) or pending.unit, language)
            self._mark_chosen(state, len(pending.candidates))
            return draft
        narrowed = self._narrow_by_form_and_size(pending.candidates, text)
        if narrowed is not None:
            if len(narrowed) == 1:
                return self._add_picked(voice, state, pending, narrowed[0], text, language)
            # "सस्पेंशन 60 एम एल": only the variants that fit are asked again.
            state.pending = pending.model_copy(update={"candidates": narrowed, "retries": 0, "prompt": None})
            return TurnDraft(intent=VoiceIntent.SELECT_CANDIDATE, language=language, candidates=narrowed,
                             assistant_text=self._variant_question(narrowed, language))
        if pending.match_status == "NAMES_HEARD":
            return self._narrow_to_named_medicine(voice, state, pending, text, language)
        if pending.match_status == "STRENGTH_GUESS":
            heard_quantity, heard_unit, _ = extract_quantity_unit(text)
            if heard_quantity is None and not extract_strength_tokens(text):
                heard_quantity = extract_quantity(text)
            if (
                pending.quantity is None
                and heard_quantity is not None
                and not self.matching.suggestions_from_utterance(text)
            ):
                # "क्या आपको PANTOCID TAB चाहिए?" answered with "दो": a count
                # for the offered medicine is a yes.
                state.pending = None
                self._log_matching("strength_guess", text, pending.candidates, pending.candidates[0], "CONFIRMED")
                return self._add_candidate(
                    voice, state, pending.candidates[0], heard_quantity, heard_unit, language
                )
            # Not a plain yes/no: a medicine or strength is a new request;
            # anything else repeats the question (at most three times).
            if (
                self.matching.suggestions_from_utterance(text)
                or extract_strength_tokens(text)
                or spoken_hundreds(text)
            ):
                state.pending = None
                return self._note_dropped(pending, self._handle_text(voice, state, text, language), language)
            gave_up = self._count_retry(state, pending, language)
            if gave_up is not None:
                return gave_up
            return TurnDraft(
                intent=VoiceIntent.SELECT_CANDIDATE,
                language=language,
                candidates=pending.candidates,
                assistant_text=self._candidate_retry_prompt(pending, language),
            )

        # Live call: "650." while ARACHITOL's variant was being chosen. A
        # strength that only other medicines have means the caller moved on.
        strength_value = self._strength_only_value(text)
        if strength_value is not None:
            pending_ids = {c.medicine_id for c in pending.candidates}
            matches = self._strength_candidates(strength_value)
            if matches and not ({c.medicine_id for c in matches} & pending_ids):
                state.pending = None
                return self._offer_by_strength(voice, state, strength_value, language)

        spoken = self._selection_attributes(text, pending.candidates)
        selected = self._select_candidate(pending, text)
        if selected is None:
            explicit_name = any(
                self._mentions_candidate_name(text, candidate)
                for candidate in pending.candidates
            )
            has_attributes = bool(
                spoken.strengths or spoken.strength_units or spoken.formulations
            )
            if (explicit_name and has_attributes) or (
                spoken.strengths and len(pending.candidates) == 1
            ):
                self._log_matching(
                    "candidate_pending", text, pending.candidates, None,
                    "ATTRIBUTE_CONFLICT",
                )
                return self._not_found_draft(state, language)
            # Only the name again ("brufen") or an unclear answer: ask
            # again, and after three tries ask for the medicine afresh. A
            # count said meanwhile ("5 STRIP ...") is kept for the choice.
            heard_quantity, heard_unit, _ = extract_quantity_unit(text)
            updates = {}
            if heard_quantity is not None:
                updates["quantity"] = heard_quantity
            if heard_unit is not None:
                updates["unit"] = heard_unit
            gave_up = self._count_retry(state, pending, language, updates)
            if gave_up is not None:
                return gave_up
            self._log_matching(
                "candidate_pending", text, pending.candidates, None,
                "CLARIFICATION_REQUIRED",
            )
            return TurnDraft(
                intent=VoiceIntent.SELECT_CANDIDATE,
                language=language,
                candidates=pending.candidates,
                assistant_text=self._candidate_retry_prompt(
                    pending, language
                ),
            )

        self._log_matching(
            "candidate_pending", text, pending.candidates, selected,
            "STRICT_MATCH",
        )
        quantity, unit, _ = extract_quantity_unit(text)
        if quantity is None:
            # "गोली वाली" picks the tablet variant; without a number it is not
            # the unit (CORFLAM TAB 15'S is still counted in strips).
            unit = None
        quantity = quantity or pending.quantity
        unit = unit or pending.unit
        draft = self._add_candidate(
            voice, state, selected, quantity, unit, language
        )
        self._mark_chosen(state, len(pending.candidates))
        return draft

    def _narrow_to_named_medicine(self, voice, state, pending, text, language):
        """Answer to "BRUFEN या DOLO 650?": keep the one medicine the caller
        named. One variant is added (quantity asked if missing); several
        variants are picked by strength or offered as पहला/दूसरा."""
        chosen = [c for c in pending.candidates if self._mentions_candidate_name(text, c)]
        names = list(dict.fromkeys(c.medicine_name for c in chosen))
        if not names:
            # "PAHEL DALO" (पहला डालो): pick by position in the question.
            asked = list(dict.fromkeys(c.medicine_name for c in pending.candidates))
            position = extract_ordinal(text)
            if position is not None and 1 <= position <= len(asked):
                wanted = normalize_text(asked[position - 1])
                chosen = [c for c in pending.candidates if normalize_text(c.medicine_name) == wanted]
                names = [asked[position - 1]]
        if not names:
            # Live call: the question was built from Whisper's hint echo
            # ("CREMAFFIN ... DOLO 650") and the caller named neither, five
            # times. Ask once more for an unclear answer; a clear new request
            # (a strength such as "650.") or a second miss starts afresh.
            if pending.retries == 0 and self._strength_only_value(text) is None:
                state.pending = pending.model_copy(update={"retries": 1})
                all_names = list(dict.fromkeys(c.medicine_name for c in pending.candidates))
                return TurnDraft(
                    intent=VoiceIntent.SELECT_CANDIDATE,
                    language=language,
                    candidates=pending.candidates,
                    assistant_text=self._which_medicine_prompt(all_names, language),
                )
            state.pending = None
            return self._handle_text(voice, state, text, language)
        if len(names) > 1:
            gave_up = self._count_retry(state, pending, language)
            if gave_up is not None:
                return gave_up
            all_names = list(dict.fromkeys(c.medicine_name for c in pending.candidates))
            return TurnDraft(
                intent=VoiceIntent.SELECT_CANDIDATE,
                language=language,
                candidates=pending.candidates,
                assistant_text=self._which_medicine_prompt(all_names, language),
            )
        count_text = self._without_medicine_name(text, chosen[0])
        quantity, unit, _ = extract_quantity_unit(count_text)
        quantity = quantity or pending.quantity
        unit = unit or pending.unit
        if len(chosen) == 1:
            selected = chosen[0]
        else:
            selected = self._select_candidate_from_strength(chosen, text)
        if selected is not None:
            self._log_matching("candidate_pending", text, pending.candidates, selected, "STRICT_MATCH")
            draft = self._add_candidate(voice, state, selected, quantity, unit, language)
            self._mark_chosen(state, len(pending.candidates))
            return draft
        state.pending = pending.model_copy(update={
            "candidates": chosen, "match_status": "NAME_HEARD",
            "quantity": quantity, "unit": unit,
        })
        return TurnDraft(
            intent=VoiceIntent.SELECT_CANDIDATE,
            language=language,
            candidates=chosen,
            assistant_text=self._candidate_prompt(chosen, language, fuzzy=False),
        )

    def _count_retry(self, state, pending, language, updates=None):
        retries = pending.retries + 1
        if retries >= 3:
            return self._give_up(state, pending, VoiceIntent.SELECT_CANDIDATE, language)
        state.pending = pending.model_copy(update={"retries": retries, **(updates or {})})
        return None

    def _give_up(self, state, pending, intent, language: str) -> TurnDraft:
        """The same question was not understood three or four times: that one
        medicine is left out and named in the read-back (it was asked for, so it
        is never dropped silently); the next open question or the order goes on."""
        name = self._open_name(pending)
        self._remember_unresolved(state, [name])
        state.pending = None
        resumed = self._resume_deferred(state)
        head_hi = f"{name} साफ़ समझ नहीं आई, इसलिए अभी नहीं जोड़ी। " if name else "माफ़ कीजिए, साफ़ समझ नहीं आया। "
        head_en = f"I could not catch {name}, so it is not added. " if name else "Sorry, I did not catch that. "
        if resumed is not None:
            tail_hi, tail_en = "अब " + self._deferred_question(resumed, "hi"), "Next: " + self._deferred_question(resumed, "en")
        else:
            tail_hi, tail_en = _COLLECT_NEXT_HI, _COLLECT_NEXT_EN
        return TurnDraft(intent=intent, language=language, assistant_text=_text(head_hi + tail_hi, head_en + tail_en, language))

    def _variant_question(self, candidates, language: str) -> str:
        """"BRUFEN 200MG चाहिए, 400MG या 600MG?" - the part that differs
        between variants, in catalogue order (so पहला/दूसरा still work)."""
        labels = [spoken_name(c, alternatives=candidates) for c in candidates]
        parts = [label.split() for label in labels]
        prefix: list[str] = []
        for column in zip(*parts):
            if all(word == column[0] for word in column):
                prefix.append(column[0])
            else:
                break
        rest = [p[len(prefix):] for p in parts]
        suffix: list[str] = []
        for column in zip(*(r[::-1] for r in rest)):
            if all(word == column[0] for word in column) and all(len(r) > len(suffix) + 1 for r in rest):
                suffix.insert(0, column[0])
            else:
                break
        options = [" ".join(r[: len(r) - len(suffix)]) for r in rest]
        if 2 <= len(options) <= 4 and prefix and all(options) and len(set(options)) == len(options):
            base = " ".join(prefix)
            middle_hi = "".join(f", {o}" for o in options[1:-1])
            middle_en = "".join(f", {o}" for o in options[1:-1])
            return _text(
                f"{base} {options[0]} चाहिए{middle_hi} या {options[-1]}?",
                f"Do you want {base} {options[0]}{middle_en} or {options[-1]}?",
                language,
            )
        if 2 <= len(labels) <= 4:
            return _text(
                ", ".join(labels[:-1]) + f" या {labels[-1]} में से कौन सी दवा चाहिए?",
                "Which one do you want: " + ", ".join(labels[:-1]) + f" or {labels[-1]}?",
                language,
            )
        return _text(
            "पहला, दूसरा, या strength बताएं: ",
            "Please say first, second, or strength: ",
            language,
        ) + self._format_candidates(candidates)

    _FORM_FAMILIES = {
        "tablet": {"tab", "tabs", "tablet", "tablets", "goli", "goliyan", "गोली",
                   "गोलियां", "गोलियाँ", "टैबलेट", "टेबलेट", "cap", "caps",
                   "capsule", "capsules", "कैप्सूल", "कैप", "कैपसूल"},
        "liquid": {"syrup", "syp", "susp", "suspension", "सिरप", "सस्पेंशन",
                   "liquid", "sirap", "sirup"},
        "injection": {"inj", "injection", "injections", "इंजेक्शन", "injekshan"},
        # DR. ORTHO comes as BALM, CAP and OIL: the form word is never swapped.
        "balm": {"balm", "बाम", "बॉम", "बाम्ब"},
        "oil": {"oil", "ऑयल", "आयल", "ऑइल", "आइल", "तेल"},
    }

    def _families(self, text: str) -> set[str]:
        tokens = {fold_latin(t) for t in normalize_text(text).split()}
        return {family for family, words in self._FORM_FAMILIES.items() if tokens & words}

    def _answers_open_question(self, state, pending, text: str):
        """An open variant question whose option has a word the reply says
        and the current question's options do not."""
        if self._select_candidate_from_words(pending.candidates + pending.candidates[:1], text) is not None:
            return None
        for question in state.open:
            if question.kind == "candidate" and len(question.candidates) > 1:
                choice = self._select_candidate_from_words(question.candidates, text)
                if choice is not None and not any(c.medicine_id == choice.medicine_id for c in pending.candidates):
                    return question, choice
        return None

    def _form_of(self, candidate) -> set[str]:
        return self._families(f"{candidate.medicine_name} {candidate.description or ''}")

    def _one_by_form_and_words(self, candidates, text: str):
        """The one candidate that fits the spoken form ("टैबलेट") and, among
        several, the word only its description has ("फ्रेश")."""
        spoken = self._families(text)
        if not spoken:
            return None
        fitting = [c for c in candidates if spoken & self._form_of(c)]
        if len(fitting) > 1:
            return self._select_candidate_from_words(fitting, text)
        return fitting[0] if fitting else None

    def _select_variant_by_words(self, candidates, text: str, unit) -> MedicineMatchCandidate | None:
        """"Limsi Zinc" / "Corflam के दो पत्ते" / "Calpol syrup": one variant of
        one medicine fits a word only its description has, its form (syrup,
        tablet), or the pack the caller counted in (पत्ते are tablets)."""
        if len({normalize_text(c.medicine_name) for c in candidates}) != 1 or len(candidates) < 2:
            return None
        if self._selection_strengths(text, candidates):
            return None  # a strength was said: only the strength decides
        selected = self._select_candidate_from_words(candidates, text) or self._select_candidate_by_form(candidates, text)
        if selected is not None:
            return selected
        if self._families(text):
            return None  # a form was said and fits none: the pack never overrides it
        if unit in (OrderUnit.STRIP, OrderUnit.TABLET, OrderUnit.BOTTLE):
            wanted = OrderUnit.BOTTLE if unit == OrderUnit.BOTTLE else OrderUnit.STRIP
            packs = [c for c in candidates if default_unit_for(c.description) == wanted]
            if len(packs) == 1:
                return packs[0]
        return None

    @staticmethod
    def _narrow_by_pack(candidates, unit):
        """"दो बॉटल" asks only between the liquids, "दो पत्ते" between tablets."""
        if unit not in (OrderUnit.STRIP, OrderUnit.TABLET, OrderUnit.BOTTLE) or len(candidates) < 2:
            return candidates
        wanted = OrderUnit.BOTTLE if unit == OrderUnit.BOTTLE else OrderUnit.STRIP
        packs = [c for c in candidates if default_unit_for(c.description) == wanted]
        return packs or candidates

    def _select_candidate_by_form(self, candidates, text):
        """"गोली वाली" / "syrup" / "injection" between a tablet and a liquid."""
        spoken = self._families(text)
        if len(spoken) != 1 or len(candidates) < 2:
            return None
        matches = [
            c for c in candidates
            if spoken & self._families(f"{c.medicine_name} {c.description or ''}")
        ]
        return matches[0] if len(matches) == 1 else None

    def _strength_only_value(self, text: str) -> str | None:
        """"650." / "600 mg" / "छह सौ": Whisper kept only the strength of
        "DOLO 650". A small number alone is a count, not a strength."""
        values = extract_strength_tokens(text) | spoken_hundreds(text)
        if len(values) != 1:
            return None
        value = next(iter(values))
        normalized = normalize_spoken_strengths(text)
        for token in normalize_text(normalized).split():
            if token.isdigit() or re.fullmatch(r"\d+(?:mg|mcg|ml|gm|g|iu)", token):
                continue
            if fold_latin(token) not in STRENGTH_ONLY_WORDS:
                return None
        has_unit = bool(re.search(r"\d\s*(?:mg|mcg|ml|gm|g|iu)(?!\w)", normalized, re.IGNORECASE))
        if not value.isdigit():
            return None
        if int(value) <= self.settings.max_order_item_quantity and not has_unit:
            return None
        return value

    def _strength_apart_from_names(self, text, candidates):
        """The one candidate fitting a strength said apart from the names:
        "brufan 200 MG CEROM" -> BRUFEN 200MG. The 650 in "DOLO 650" is part
        of a name, and digits stuck to junk ("cainu650") are not counted."""
        rest = text
        for candidate in {c.medicine_name: c for c in candidates}.values():
            rest = self._without_medicine_name(rest, candidate)
        rest = normalize_spoken_strengths(rest)
        said = {
            str(int(match.group(1)))
            for match in re.finditer(r"(?<![^\W\d_])(\d{2,4})(?!\d)", rest)
        } | spoken_hundreds(rest)
        for candidate in candidates:
            said -= pack_size_tokens(candidate.description or "")
        if not said:
            return None
        spoken = attributes_from_text(rest, strengths=said)
        fitting = [c for c in candidates if strictly_matches(c, spoken)]
        return fitting[0] if len(fitting) == 1 else None

    def _strength_with_count(self, text: str):
        """"200 के 2 पत्ते चाहिए" with the name lost: (strength, count, unit),
        when nothing but a strength, a count and filler words was heard."""
        quantity, unit, remaining = extract_quantity_unit(text)
        if quantity is None:
            return None
        values = extract_strength_tokens(text) | spoken_hundreds(remaining)
        if len(values) != 1:
            return None
        value = next(iter(values))
        has_unit = bool(re.search(r"\d\s*(?:mg|mcg|ml|gm|g|iu)(?!\w)", normalize_spoken_strengths(remaining), re.IGNORECASE))
        if not value.isdigit() or (int(value) <= self.settings.max_order_item_quantity and not has_unit):
            return None
        leftover = [
            token for token in clean_medicine_query(split_spoken_hundreds(remaining)[1]).split()
            if len(token) > 1 and fold_latin(token) not in STRENGTH_ONLY_WORDS
        ]
        if leftover:
            return None
        return value, quantity, unit

    def _strength_guess_question(self, pending, language: str) -> str:
        candidate = pending.candidates[0]
        label = spoken_name(candidate)
        if pending.quantity is None:
            return _text(
                f"क्या आपको {label} चाहिए? हाँ या नहीं बोलें।",
                f"Do you want {label}? Please say yes or no.",
                language,
            )
        unit = _guess_unit(pending.unit, candidate)
        return _text(
            f"क्या आपको {label} की {pending.quantity} {_unit_label(unit, 'hi')} चाहिए? हाँ या नहीं बोलें।",
            f"Do you want {pending.quantity} {_PLURAL_EN[OrderUnit(unit).value]} of {label}? Please say yes or no.",
            language,
        )

    def _strength_not_listed(
        self, state, candidates, text: str, quantity, unit, language: str
    ) -> TurnDraft | None:
        """"PANTOCID 40" when the list has PANTOCID TAB with no strength: offer it.

        Saying "not found" for a medicine that is in the list made callers give
        up. Nothing is added without the caller's yes or choice.
        """
        names = {normalize_text(c.medicine_name) for c in candidates}
        if not candidates or len(names) != 1:
            return None
        if not self._selection_attributes(text, candidates).strengths:
            return None
        if any(attributes_from_candidate(c).strengths for c in candidates):
            # A different listed strength ("DOLO 200" when only 650MG is
            # listed) is never offered in its place: a different dose.
            return None
        name = candidates[0].medicine_name
        status = "STRENGTH_GUESS" if len(candidates) == 1 else "CLARIFICATION_REQUIRED"
        state.pending = VoicePendingState(
            kind="candidate",
            candidates=candidates,
            quantity=quantity,
            unit=unit,
            requested_text=text,
            match_status=status,
        )
        question = (
            self._strength_guess_question(state.pending, language)
            if status == "STRENGTH_GUESS"
            else self._variant_question(candidates, language)
        )
        return TurnDraft(
            intent=VoiceIntent.ADD_ITEM,
            language=language,
            candidates=candidates,
            assistant_text=_text(
                f"{name} की यह strength हमारी लिस्ट में नहीं है। ",
                f"That strength of {name} is not in our list. ",
                language,
            ) + question,
        )

    def _listed_strengths_draft(
        self, state, candidates, text: str, quantity, unit, language: str
    ) -> TurnDraft | None:
        """"वेलेंटास 200" when the list has 25, 50 and 100: say so and ask which.

        A different dose is never offered as a yes/no; the caller has to say
        the strength they want. Nothing is added on this turn.
        """
        names = {normalize_text(c.medicine_name) for c in candidates}
        heard = self._selection_attributes(text, candidates).strengths
        if not candidates or len(names) != 1 or not heard:
            return None
        if not any(attributes_from_candidate(c).strengths for c in candidates):
            return None
        if len(heard) > 1:
            # "atorfit 10 5 पत्ते": two numbers are never one strength "10/5".
            return None
        name = candidates[0].medicine_name
        said = "/".join(sorted(heard))
        state.summary_digest = None
        # "VALENTAS 200 हमारी लिस्ट में नहीं है", but "DOLO 650 की 200 strength".
        missing_hi = f"{name} की {said} strength" if re.search(r"\d", name) else f"{name} {said}"
        missing_en = f"Strength {said} of {name}" if re.search(r"\d", name) else f"{name} {said}"
        if len(candidates) == 1:
            state.pending = None
            label = spoken_name(candidates[0])
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                assistant_text=_text(
                    f"{missing_hi} हमारी लिस्ट में नहीं है। लिस्ट में {label} है।",
                    f"{missing_en} is not in our list. We have {label}.",
                    language,
                ),
            )
        state.pending = VoicePendingState(
            kind="candidate",
            candidates=candidates,
            quantity=quantity,
            unit=unit,
            requested_text=text,
            match_status="CLARIFICATION_REQUIRED",
        )
        return TurnDraft(
            intent=VoiceIntent.ADD_ITEM,
            language=language,
            candidates=candidates,
            assistant_text=_text(
                f"{missing_hi} हमारी लिस्ट में नहीं है। ",
                f"{missing_en} is not in our list. ",
                language,
            ) + self._variant_question(candidates, language),
        )

    def _strength_candidates(self, value: str) -> list[MedicineMatchCandidate]:
        candidates = []
        for medicine in self.matching.repository.list_all_active():
            candidate = MedicineMatchCandidate(
                medicine_id=medicine.medicine_id,
                medicine_name=medicine.medicine_name,
                description=medicine.description,
                match_type="EXACT_NAME",
            )
            if value in attributes_from_candidate(candidate).strengths:
                candidates.append(candidate)
        return sorted(candidates, key=lambda c: c.medicine_id)

    def _offer_by_strength(
        self, voice, state, value: str, language: str, quantity=None, unit=None,
        ask_first: bool = False,
    ) -> TurnDraft:
        """Only the strength was heard: offer the catalogue medicine(s) that
        have it. One match asks its quantity (the caller hears the name and
        can say नहीं); several ask which; none asks for the name."""
        candidates = self._strength_candidates(value)
        self._log_matching("strength_only", value, candidates, None, "STRENGTH_ONLY")
        if not candidates:
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                assistant_text=_text(
                    "कौन सी दवा चाहिए? कृपया दवा का नाम भी बताएं।",
                    "Which medicine do you want? Please say its name too.",
                    language,
                ),
            )
        if len(candidates) == 1 and ask_first and quantity is not None:
            # Live call: "200 K 2 PAKTA CHAHIYAY" (no name heard). Ask like a
            # pharmacist would instead of adding a guess or saying not found.
            unit = unit or default_unit_for(candidates[0].description)
            state.pending = VoicePendingState(
                kind="candidate",
                candidates=candidates,
                quantity=quantity,
                unit=unit,
                requested_text=value,
                match_status="STRENGTH_GUESS",
            )
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                candidates=candidates,
                assistant_text=self._strength_guess_question(state.pending, language),
            )
        if len(candidates) == 1:
            return self._add_candidate(voice, state, candidates[0], quantity, unit, language)
        names = list(dict.fromkeys(normalize_text(c.medicine_name) for c in candidates))
        status = "CLARIFICATION_REQUIRED" if len(names) == 1 else "NAMES_HEARD"
        state.pending = VoicePendingState(
            kind="candidate",
            candidates=candidates,
            quantity=quantity,
            unit=unit,
            requested_text=value,
            match_status=status,
        )
        if status == "CLARIFICATION_REQUIRED":
            prompt = self._candidate_prompt(candidates, language, fuzzy=False)
        else:
            labels = [spoken_name(c, alternatives=candidates) for c in candidates]
            prompt = self._which_medicine_prompt(labels, language)
        return TurnDraft(
            intent=VoiceIntent.ADD_ITEM,
            language=language,
            candidates=candidates,
            assistant_text=prompt,
        )

    def _which_medicine_prompt(self, names: list[str], language: str) -> str:
        return _text(
            "कौन सी दवा चाहिए: " + " या ".join(names) + "? सिर्फ़ दवा का नाम बताएं।",
            "Which medicine do you want: " + " or ".join(names) + "? Just say its name.",
            language,
        )

    def _without_medicine_name(
        self, text: str, candidate: MedicineMatchCandidate
    ) -> str:
        """The caller's words minus the medicine's own name and aliases:
        "DOLO 650 2" -> "2", "dolo650" -> "", "डोलो के दो पत्ते" -> "के दो पत्ते"."""
        name = normalize_text(candidate.medicine_name or "")
        if not name:
            return text
        phrases = {name} | {
            alias for alias, target in self.matching._aliases().items() if target == name
        }
        for phrase in sorted(phrases, key=len, reverse=True):
            pattern = r"(?<!\w)" + r"\W*".join(re.escape(t) for t in phrase.split()) + r"(?!\w)"
            text = re.sub(pattern, " ", text, flags=re.IGNORECASE)
        return text

    def _unclear_new_name(self, text: str, offered):
        # Only one listed medicine sounds like it: it is offered as a yes/no.
        # Several ("Ramafren" ~ four CREMAFFINs) keep the current question, so
        # a following "पहले वाली" still answers the question the caller heard.
        """Live call 2026-12-11: "Gramphin Plus." while CORFLAM was asked was
        neither yes nor no, so the question was repeated and the medicine was
        lost. A name-only reply that sounds like another listed medicine (and
        like none of the offered ones) is a new request: it gets its own
        question; the open one is kept and asked again."""
        words = [w for w in normalize_text(text).split()
                 if len(w) >= 4 and not any(ch.isdigit() for ch in w)
                 and w not in self._LIST_FILLER_WORDS and w not in self._LEAD_IN_WORDS
                 and w not in self._NOT_NAME_WORDS and w not in self._YES_CUES and w not in self._NEGATION]
        if not words or is_plain_negative(text) or re.search(r"\d", text) \
                or any(t in ORDINAL_WORDS for t in normalize_text(text).split()) \
                or extract_quantity_unit(text)[0] is not None or len(normalize_text(text).split()) > 4:
            return None  # a pick, a count or a sentence: the question's own answer paths
        found = self.matching.search(clean_medicine_query(text) or text)
        offered_ids = {c.medicine_id for c in offered}
        offered_brands = {brand_key(c.medicine_name) for c in offered}
        rest = normalize_text(clean_medicine_query(text) or text).split()[1:]
        fits = [c for c in found.candidates
                if all(w in normalize_text(f"{c.medicine_name} {c.description or ''}").split() for w in rest)]
        if len(fits) != 1 or any(
                c.medicine_id in offered_ids or brand_key(c.medicine_name) in offered_brands
                for c in found.candidates):
            return None

        def add_new(voice, state, language):
            state.pending = None
            parsed = self._parse_intent(text, language, None)
            return self._handle_add(voice, state, parsed, text, language)

        return add_new

    def _names_another_medicine(self, text: str, current_names: set[str]):
        """Live call: while BRUFEN's quantity was pending, the caller said
        "ARACHITOL INJ ... BOX" and BRUFEN got the unit "box". A different
        catalogue name means the caller moved on: start adding that one."""
        mentioned = self.matching.suggestions_from_utterance(text)
        current = {normalize_text(name) for name in current_names}
        if mentioned and any(normalize_text(c.medicine_name) in current for c in mentioned):
            return None
        if not mentioned:
            # "thyronorm के 5 पत्ते" while AMLODAC is asked: a listed brand
            # said without its full name is still another medicine.
            said = self.matching.brands_in_utterance(text)
            if not said or said & {brand_key(name) for name in current_names}:
                return None

        def add_new(voice, state, language):
            state.pending = None
            parsed = self._parse_intent(text, language, None)
            return self._handle_add(voice, state, parsed, text, language)

        return add_new

    def _handle_quantity_pending(
        self,
        voice: VoiceSession,
        state: VoiceState,
        text: str,
        language: str,
    ) -> TurnDraft:
        pending = state.pending
        if pending is None or pending.medicine_id is None:
            state.pending = None
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                assistant_text=_text(
                    "कृपया दवा का नाम दोबारा बताएं।",
                    "Please say the medicine name again.",
                    language,
                ),
            )
        pending_candidate = MedicineMatchCandidate(
            medicine_id=pending.medicine_id,
            medicine_name=pending.medicine_name or "",
            description=pending.description or "",
            match_type="EXACT_NAME",
        )
        if (self._VOLUME.search(text) and extract_quantity_unit(self._without_volume(text))[0] is None
                and not re.search(r"\d", self._without_volume(text))):
            # Client call 2026-12-08: "सस्पेंशन 60 एम एल" to CEROM's count added
            # 60 strips. A size is never a count: ask again.
            return TurnDraft(intent=VoiceIntent.ADD_ITEM, language=language, assistant_text=_text(
                "यह पैक का साइज़ है, गिनती नहीं। ", "That is the pack size, not a count. ", language,
            ) + self._quantity_prompt(pending_candidate, None, pending.unit, language))
        named = self._without_medicine_name(text, pending_candidate)
        if named != text:
            # "ब्रोफेन 200 के 5 पत्ते जोड़ दो" to "BRUFEN 200MG की कितनी स्ट्रिप?":
            # the name and its own strength are not the count.
            for value in attributes_from_candidate(pending_candidate).strengths:
                named = re.sub(rf"(?<!\w){re.escape(value)}\s*(?:mg|एमजी)?(?!\w)", " ", named, flags=re.IGNORECASE)
            quantity, unit, _ = extract_quantity_unit(named)
            if quantity is not None and not has_ambiguous_quantity(named):
                return self._add_candidate(voice, state, pending_candidate, quantity, unit or pending.unit, language)
        switched = self._names_another_medicine(text, {pending.medicine_name or ""})
        if switched is not None:
            if pending.chosen:
                self._defer(state, pending)
            return switched(voice, state, language)

        parsed_new = self._parse_intent(text, language, None)
        mentions_pending = self._mentions_candidate_name(text, pending_candidate)
        new_medicine = bool(parsed_new.medicine_query) and not mentions_pending
        if new_medicine and self._explicit_add_request(text):
            state.pending = None
            return self._handle_add(voice, state, parsed_new, text, language)
        said_count, said_unit, said_rest = extract_quantity_unit(text)
        said_query = clean_medicine_query(said_rest)
        sounds_like = self.matching.search(said_query).candidates if said_query else []
        if (new_medicine and said_count is not None and said_unit is not None
                and self._has_name_words(said_query) and not spoken_hundreds(text)
                and sounds_like and all(c.medicine_id != pending.medicine_id for c in sounds_like)):
            # Live call 2026-12-11: "फोर फ्लैम टैब 5 पत्ते" while ARACHITOL's
            # count was asked was taken as ARACHITOL's answer and the new
            # medicine was lost. A name with its own count is a new request;
            # the open count question waits and is asked again.
            self._defer(state, pending)
            state.pending = None
            return self._handle_add(voice, state, parsed_new, text, language)

        # Live call 2026-11-20: repeating "DOLO 650" was read as 650 strips, and
        # "DOLO 650 2" as strengths {650, 2}. The count and any strength come
        # from what the caller said besides the medicine's own name.
        count_text = self._without_medicine_name(text, pending_candidate)
        quantity, unit, remaining = extract_quantity_unit(count_text)
        if quantity is None:
            quantity = extract_quantity(count_text)
        if quantity is None and set(normalize_text(count_text).split()) & DO_AS_ENGLISH_WORDS:
            # Answer to "how many?": Whisper often writes दो as "those" or "doe".
            quantity = 2
        if quantity is None:
            # "DO SHRIP", "the two strip": the count is there, the unit garbled.
            quantity = first_quantity_word(split_spoken_hundreds(count_text)[1])
        # "650." or "छह सौ पचास" while DOLO 650's count is asked: Whisper kept
        # only the strength. Another medicine's strength means the caller
        # moved on; this medicine's own strength is not a count.
        said_strengths = spoken_hundreds(count_text)
        if quantity is not None and quantity > self.settings.max_order_item_quantity:
            said_strengths = said_strengths | {str(quantity)}
        own_strengths = attributes_from_candidate(pending_candidate).strengths
        if said_strengths:
            if said_strengths <= own_strengths:
                if quantity is not None and str(quantity) in said_strengths:
                    quantity = None
            elif len(said_strengths) == 1:
                value = next(iter(said_strengths))
                if any(c.medicine_id != pending.medicine_id for c in self._strength_candidates(value)):
                    # "char sau ke do patte" for a pending BRUFEN 200: BRUFEN 400,
                    # and the two strips are kept.
                    count = None if quantity is None or str(quantity) in said_strengths else quantity
                    # Live call 2026-12-10: "400" while CORFLAM's bottles were
                    # asked dropped CORFLAM. Keep its question for afterwards.
                    self._defer(state, pending)
                    state.pending = None
                    return self._offer_by_strength(
                        voice, state, value, language, count, unit if count else None
                    )
        strength_text = remaining
        if quantity is not None:
            strength_text = re.sub(rf"(?<!\d){quantity}(?!\d)", " ", remaining, count=1)

        spoken = self._selection_attributes(strength_text, [pending_candidate])
        enforce_attributes = bool(
            parsed_new.medicine_id
            or spoken.strength_units
            or mentions_pending
            or (new_medicine and self._explicit_add_request(text))
        )
        if enforce_attributes and not strictly_matches(pending_candidate, spoken):
            self._log_matching(
                "quantity_pending", text, [pending_candidate], None,
                "ATTRIBUTE_CONFLICT",
            )
            return self._not_found_draft(state, language)

        if has_ambiguous_quantity_answer(count_text):
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                assistant_text=self._repeat_quantity_text(language),
            )

        quantity = quantity or pending.quantity
        unit = unit or pending.unit
        if quantity is None:
            # Live calls: Whisper mangled the count ("NG", "DOCH", "PIPE
            # POTCH") and the same question was asked up to 7 times. Each miss
            # now gets a clearer question; after four the agent starts over.
            retries = pending.retries + 1
            if retries >= 4:
                return self._give_up(state, pending, VoiceIntent.ADD_ITEM, language)
            state.pending = pending.model_copy(update={"retries": retries, "unit": unit})
            return TurnDraft(
                intent=VoiceIntent.ADD_ITEM,
                language=language,
                assistant_text=self._quantity_retry_prompt(
                    pending_candidate, unit, retries, language
                ),
            )
        self._log_matching(
            "quantity_pending", text, [pending_candidate], pending_candidate,
            "STRICT_MATCH",
        )
        return self._add_candidate(
            voice, state, pending_candidate, quantity, unit, language
        )

    def _correction_input(self, voice: VoiceSession, text: str) -> tuple[list[dict], str]:
        """Cart items, and the text with spoken names written as in the cart.

        The alias "डोलो" -> "DOLO 650" never matched the cart's "DOLO-650", so
        "डोलो की मात्रा तीन कर दो" could not find the item."""
        items = [{"id": i.id, "medicine_id": i.medicine_id,
                  "medicine_name": i.medicine.medicine_name,
                  "description": i.medicine.description} for i in voice.order_session.items]
        from app.services.voice.intent import normalize_spoken_strengths
        correction_text = normalize_spoken_strengths(text)
        cart_names = {normalize_text(item["medicine_name"]): item["medicine_name"] for item in items}
        for alias, target in sorted(self.matching._aliases().items(), key=lambda pair: -len(pair[0])):
            name = cart_names.get(normalize_text(target))
            if name is None:
                continue
            correction_text = re.sub(rf"(?<!\w){re.escape(alias)}(?!\w)", lambda _: name, correction_text, flags=re.IGNORECASE)
        for normalized, name in cart_names.items():
            # "DOLO 650" said for "DOLO-650", and "DOLO-650 650": the name once.
            spaced = r"[\s-]*".join(re.escape(word) for word in normalized.split())
            correction_text = re.sub(rf"(?<!\w){spaced}(?:\s+(?:{'|'.join(re.findall(r'[0-9]+', name)) or '(?!)'}))?(?!\w)",
                                     lambda _: name, correction_text, flags=re.IGNORECASE)
        return items, correction_text

    def _detect_update(self, voice: VoiceSession, correction_text: str, items: list[dict]):
        """detect_correction, plus a new count said without a unit
        ("डोलो की मात्रा तीन कर दो"): the item keeps its own unit."""
        result = detect_correction(correction_text, items)
        if result.intent != "CLARIFY_QUANTITY":
            return result
        # "कर दो" is the verb, never the count 2.
        base = " ".join(self._UPDATE_VERB.sub(" ", correction_text).split())
        quantity, unit, _ = extract_quantity_unit(base)
        if quantity is None:
            quantity = extract_quantity(base)
        if quantity is None or unit is not None:
            return result
        probe = detect_correction(f"{base} पत्ते कर दो", items)
        if probe.intent != "UPDATE_ITEM" or probe.quantity != quantity:
            return result
        item = next(i for i in voice.order_session.items if i.id == probe.item_id)
        return replace(probe, unit=item.unit.value if hasattr(item.unit, "value") else item.unit)

    _UPDATE_JOINER = re.compile(r"\s*(?:,|।|(?<!\S)(?:और|and|aur)(?!\S))\s*", re.IGNORECASE)
    _UPDATE_VERB = re.compile(r"(?<!\S)(?:कर\s+दो|कर\s+दीजिए|कर\s+दें|करो|करें|कीजिए|कर|kar\s+do|karo|kar|make)(?!\S)", re.IGNORECASE)

    def _update_several(self, voice: VoiceSession, state: VoiceState, text: str, language: str) -> TurnDraft | None:
        """"डोलो तीन पत्ते कर दो और डाइजीन दो पत्ते": one new quantity per
        medicine. Applied only when every part names a different cart item
        with its own count; anything unclear falls back to the one-item path."""
        parts = [part for part in self._UPDATE_JOINER.split(text) if part.strip()]
        if len(parts) < 2 or not voice.order_session.items:
            return None
        results = []
        for part in parts:
            if not self._UPDATE_VERB.search(part):
                part = f"{part} कर दो"
            items, correction_text = self._correction_input(voice, part)
            result = self._detect_update(voice, correction_text, items)
            if result.intent != "UPDATE_ITEM":
                return None
            results.append(result)
        if len({result.item_id for result in results}) != len(results):
            return None
        order_session = None
        for result in results:
            order_session = self.orders.update_item(
                voice.order_session.session_id, result.item_id,
                OrderItemUpdate(quantity=result.quantity, unit=OrderUnit(result.unit) if result.unit else None))
        state.guard.correction_completed()
        state.summary_digest = None
        state.pending = None
        state.last_item_id = results[-1].item_id
        updated = [next(i for i in order_session.items if i.id == result.item_id) for result in results]
        said = "; ".join(f"{spoken_name(i)} {i.quantity} {_unit_label(i.unit, language)}" for i in updated)
        return TurnDraft(
            intent=VoiceIntent.UPDATE_ITEM,
            language=language,
            assistant_text=_text(f"आइटम अपडेट हो गए: {said}.", f"Updated the items: {said}.", language),
            order_summary=self._safe_summary_from_session(order_session, language),
        )

    def _handle_update(
        self,
        voice: VoiceSession,
        state: VoiceState,
        parsed: ParsedIntent,
        text: str,
        language: str,
    ) -> TurnDraft:
        state.guard.correction_started()
        state.summary_digest = None
        several = self._update_several(voice, state, text, language)
        if several is not None:
            return several
        if has_ambiguous_quantity(text):
            summary = self.orders.get_summary(voice.order_session.session_id)
            return TurnDraft(
                intent=VoiceIntent.UPDATE_ITEM,
                language=language,
                assistant_text=self._repeat_quantity_text(language),
                order_summary=self._safe_summary(summary, language),
            )
        items, correction_text = self._correction_input(voice, text)
        swapped = self._replace_medicine(voice, state, text, items, language)
        if swapped is not None:
            return swapped
        result = self._detect_update(voice, correction_text, items)
        if result.intent == "CLARIFY_MEDICINE":
            # "दोनों 650 की चार की जगह सात" (DOLO 650 misheard): a strength said
            # that exactly one order item has names that item.
            said = {w for w in normalize_text(text).split() if w.isdigit() and int(w) > self.settings.max_order_item_quantity}
            owners = [i for i in items if said & description_strength_tokens(f"{i['medicine_name']} {i['description'] or ''}")]
            new_quantity, new_unit = parse_quantity(text)
            if said and len(owners) == 1 and new_quantity:
                result = replace(result, intent="UPDATE_ITEM", item_id=owners[0]["id"],
                                 medicine_id=owners[0]["medicine_id"], quantity=new_quantity, unit=new_unit)
        explicit_reference = contains_medicine_id(text) or extract_ordinal(text) or mentions_last_item(text)
        if result.intent == "UPDATE_ITEM":
            item = next(i for i in voice.order_session.items if i.id == result.item_id)
            prompt = None
        elif explicit_reference:
            item, prompt = self._resolve_item(voice, state, text, language)
        elif result.intent == "CLARIFY_MEDICINE" and items:
            names = list(dict.fromkeys(spoken_name(MedicineMatchCandidate(
                medicine_id=i["medicine_id"], medicine_name=i["medicine_name"],
                description=i["description"], match_type="EXACT_NAME")) for i in items))
            item, prompt = None, _text(
                "किस दवा की मात्रा बदलनी है: " + ", ".join(names) + "? दवा का नाम और नई मात्रा बताइए।",
                "Which medicine should I change: " + ", ".join(names) + "? Say its name and the new quantity.",
                language,
            )
        else:
            # Live call: a Hindi caller got this English-only message.
            item, prompt = None, _text(
                "कृपया दवा, strength, नई मात्रा और इकाई साफ़ बताएं।",
                result.message or "Please specify the exact medicine, strength, new quantity and unit.",
                language,
            )
        if item is None:
            return TurnDraft(
                intent=VoiceIntent.UPDATE_ITEM,
                language=language,
                assistant_text=prompt or "",
            )

        if result.intent == "UPDATE_ITEM":
            quantity, unit = result.quantity, OrderUnit(result.unit) if result.unit else None
        else:
            quantity, unit, _ = extract_quantity_unit(text)
        if quantity is None:
            quantity = extract_quantity(text)
        if quantity is None and unit is None:
            quantity = parsed.quantity
            unit = parsed.unit
        if quantity is None and unit is None:
            return TurnDraft(
                intent=VoiceIntent.UPDATE_ITEM,
                language=language,
                assistant_text=_text(
                    "कृपया नई मात्रा या इकाई बताएं, जैसे मात्रा तीन स्ट्रिप।",
                    "Please say the new quantity or unit, for example three strips.",
                    language,
                ),
            )

        order_session = self.orders.update_item(
            voice.order_session.session_id,
            item.id,
            OrderItemUpdate(quantity=quantity, unit=unit),
        )
        state.last_item_id = item.id
        state.guard.correction_completed()
        state.summary_digest = None
        state.pending = None
        summary = self._safe_summary_from_session(
            order_session, language
        )
        updated = next(
            (
                current
                for current in order_session.items
                if current.id == item.id
            ),
            item,
        )
        return TurnDraft(
            intent=VoiceIntent.UPDATE_ITEM,
            language=language,
            assistant_text=_text(
                f"आइटम अपडेट हो गया: {spoken_name(updated)} "
                f"{updated.quantity} {_unit_label(updated.unit, language)}.",
                f"Updated the item: {spoken_name(updated)} "
                f"{updated.quantity} {_unit_label(updated.unit, language)}.",
                language,
            ),
            order_summary=summary,
        )

    _INSTEAD = re.compile(r"\s*(?:की|के|का)?\s*(?:जगह|बजाय|jagah|jagha)\s*|\s+instead\s+of\s+", re.IGNORECASE)

    def _replace_by_name(self, voice, state, parts: list[str], language: str) -> TurnDraft | None:
        """"डोलो की जगह सैरिडॉन कर दो": the named order item is removed and the
        new medicine is taken like any request (its count is asked if not
        said, a variant is asked if unclear). A count swap ("चार की जगह सात")
        names no new medicine and is left to the quantity correction."""
        new_names = {normalize_text(c.medicine_name) for c in self.matching.suggestions_from_utterance(parts[1])}
        old_names = {normalize_text(c.medicine_name) for c in self.matching.suggestions_from_utterance(parts[0])}
        if not new_names or not old_names or new_names & old_names:
            return None
        old, _ = self._resolve_item(voice, state, parts[0], language)
        if old is None:
            return None
        name = spoken_name(MedicineMatchCandidate(medicine_id=old.medicine_id, medicine_name=old.medicine.medicine_name,
                                                  description=old.medicine.description, match_type="EXACT_NAME"))
        self.orders.delete_item(voice.order_session.session_id, old.id)
        state.guard.correction_completed()
        state.summary_digest = None
        state.pending = None
        new_text = " ".join(self._UPDATE_VERB.sub(" ", parts[1]).split())
        draft = self._handle_text(voice, state, new_text, language)
        return replace(draft, intent=VoiceIntent.UPDATE_ITEM, assistant_text=_text(
            f"{name} हटा दी। ", f"Removed {name}. ", language) + draft.assistant_text)

    def _replace_medicine(self, voice, state, text: str, items: list[dict], language: str) -> TurnDraft | None:
        """Live Exotel call 13:25: "ब्रोफिन 200 की जगह ब्रोफिन 400 दो पत्ते" kept
        BRUFEN 200 with a new count. A different strength after "की जगह" is a
        new medicine: the old item is removed and the new one is asked as usual."""
        parts = self._INSTEAD.split(text, 1)
        if len(parts) != 2:
            return None
        limit = self.settings.max_order_item_quantity
        numbers = lambda s: {w for w in normalize_text(normalize_spoken_strengths(s)).split() if w.isdigit() and int(w) > limit}
        old_said, new_said = numbers(parts[0]), numbers(parts[1])
        if not old_said or not new_said or new_said <= old_said:
            return self._replace_by_name(voice, state, parts, language)
        owners = [i for i in items if old_said & description_strength_tokens(f"{i['medicine_name']} {i['description'] or ''}")]
        if len(owners) != 1:
            return None
        old = owners[0]
        self.orders.delete_item(voice.order_session.session_id, old["id"])
        state.guard.correction_completed()
        state.summary_digest = None
        state.pending = None
        name = spoken_name(MedicineMatchCandidate(medicine_id=old["medicine_id"], medicine_name=old["medicine_name"],
                                                  description=old["description"], match_type="EXACT_NAME"))
        draft = self._handle_text(voice, state, parts[1], language)
        return replace(draft, intent=VoiceIntent.UPDATE_ITEM, assistant_text=_text(
            f"{name} हटा दी। ", f"Removed {name}. ", language) + draft.assistant_text)

    def _handle_remove(
        self,
        voice: VoiceSession,
        state: VoiceState,
        text: str,
        language: str,
    ) -> TurnDraft:
        item, prompt = self._resolve_item(voice, state, text, language)
        if item is None:
            return TurnDraft(
                intent=VoiceIntent.REMOVE_ITEM,
                language=language,
                assistant_text=prompt or "",
            )

        medicine_name = (
            spoken_name(item.medicine)
            if item.medicine is not None
            else _text("दवा", "the medicine", language)
        )
        order_session = self.orders.delete_item(
            voice.order_session.session_id, item.id
        )
        state.pending = None
        state.summary_digest = None
        state.last_item_id = (
            max((current.id for current in order_session.items), default=None)
        )
        summary = self._safe_summary_from_session(
            order_session, language
        )
        return TurnDraft(
            intent=VoiceIntent.REMOVE_ITEM,
            language=language,
            assistant_text=_text(
                f"{medicine_name} को ऑर्डर से हटा दिया।",
                f"Removed {medicine_name} from the order.",
                language,
            ),
            order_summary=summary,
        )

    _TRAILING_CONFIRM = re.compile(
        r"[,।.]?\s*(?:और\s+|aur\s+|फिर\s+)?(?:ऑर्डर|आर्डर|order)\s+(?:कन्फर्म|कंफर्म|confirm)"
        r"(?:\s+(?:करो|कर\s+दो|कीजिए|करें|करिए|karo|kar\s+do|kijiye))?\s*[।.!]?\s*$",
        re.IGNORECASE,
    )

    _NOT_A_MEDICINE = frozenset(normalize_text(w) for w in (
        "ऑर्डर", "आर्डर", "order", "कन्फर्म", "कंफर्म", "confirm", "करो", "करें", "कीजिए", "karo",
        "हम्म", "हम", "ठीक", "है", "ना", "वाला", "वाली", "वो", "भैया", "हेलो", "hello",
    ))

    def _only_filler(self, name: str) -> bool:
        """"ऑर्डर कन्फर्म" / "हाँ जी" is not a medicine left out of the order."""
        words = [w for w in normalize_text(name).split() if not w.isdigit()]
        fillers = self._NOT_A_MEDICINE | self._LIST_FILLER_WORDS | self._LEAD_IN_WORDS
        return not words or all(w in fillers for w in words)

    def _read_back_when_asked(self, voice, state, draft: TurnDraft, language: str) -> TurnDraft:
        """The caller asked to confirm together with a new item: once nothing
        is left to ask, the order is read back for a fresh yes (never saved)."""
        if not state.confirm_after:
            return draft
        if draft.intent not in (VoiceIntent.ADD_ITEM, VoiceIntent.SELECT_CANDIDATE, VoiceIntent.UNKNOWN):
            state.confirm_after = False
            return draft
        if (state.pending is not None or state.queued or state.open or state.deferred
                or voice.status != ACTIVE or not voice.order_session.items):
            return draft
        state.confirm_after = False
        summary = self._show_summary(voice, state, language)
        added = re.split(r"\s*(?:ऑर्डर में अभी|The draft now)", draft.assistant_text, maxsplit=1)[0]
        return replace(summary, assistant_text=f"{added.strip()} {summary.assistant_text}".strip())

    def _show_summary(
        self,
        voice: VoiceSession,
        state: VoiceState,
        language: str,
    ) -> TurnDraft:
        if state.guard.pending_correction:
            # Live call 2026-11-23: a correction that was never understood
            # refused eleven "order confirm"s. Drop it and read the order back.
            state.guard.correction_completed()
            draft = self._show_summary(voice, state, language)
            return replace(draft, assistant_text=_text(
                "पिछला बदलाव समझ नहीं आया, इसलिए कुछ नहीं बदला। ", "The last change was not understood, so nothing was changed. ", language,
            ) + draft.assistant_text)
        summary = self.orders.get_summary(
            voice.order_session.session_id
        )
        if summary.can_confirm:
            state.guard.summary_presented(summary.summary_digest)
        left_out = ""
        in_order = {normalize_text(i.medicine_name) for i in summary.items}
        missing = self._ledger_missing(voice, state)
        state.unresolved = [
            name for name in state.unresolved
            if not self._only_filler(name)
        ]
        state.unresolved = [
            name for name in state.unresolved
            # 0.8: Plivo stream R4, "जीथियम एक्स एल" scores 0.69 against TAXIM-OF
            # and was left out of the read-back although it was never added.
            if not any(score >= 0.8 and normalize_text(c.medicine_name) in in_order
                       for c, score in self.matching.score_candidates(name, 1))
        ]
        # The request ledger is the final audit: every medicine asked for and
        # not in the cart is named once, by its exact variant. An older note
        # about the same medicine ("ARACHITOL") gives way to the ledger's.
        covered = {o for r in state.requests if r.status != "ADDED" for o in r.options}

        def same(note: str) -> bool:
            key = normalize_text(note)
            if any(key in normalize_text(l) or normalize_text(l) in key for l in missing):
                return True
            top = self.matching.search(clean_medicine_query(note) or note).candidates[:1]
            return bool(top) and top[0].medicine_id in covered
        # A note that says more ("DOLO 2.5") replaces the ledger's shorter label.
        missing = [next((n for n in state.unresolved if normalize_text(l) in normalize_text(n)), l) for l in missing]
        missing = list(dict.fromkeys(missing))
        state.unresolved = missing + [n for n in state.unresolved if n not in missing and not same(n)]
        if state.unresolved and summary.items:
            # Live Exotel call 13:38: CEROM and ANAFORTAN were never added and
            # "हाँ जी" confirmed without a word about them.
            left_out = _text("ये दवाइयाँ ऑर्डर में नहीं जुड़ीं: " + ", ".join(state.unresolved) + "। ",
                             "These were not added: " + ", ".join(state.unresolved) + ". ", language)
            state.unresolved = []
        safe_summary = self._safe_summary(summary, language)
        state.summary_digest = (
            summary.summary_digest if summary.can_confirm else None
        )
        if summary.can_confirm:
            state.read_back_digest = summary.summary_digest
        return TurnDraft(
            intent=VoiceIntent.SHOW_SUMMARY,
            language=language,
            assistant_text=left_out + self._summary_text(summary, language),
            order_summary=safe_summary,
        )

    def _handle_confirm(
        self,
        voice: VoiceSession,
        state: VoiceState,
        language: str,
    ) -> TurnDraft:
        self._abandon_queue(state, language, deferred=True)
        if state.guard.pending_correction:
            state.pending = None
            return self._show_summary(voice, state, language)
        if state.pending is not None:
            # Live call: Whisper heard "हाँ" as "CREMAFFIN", which opened a new
            # item choice, and every "confirm" after that was refused. The
            # half-chosen item was never added: drop it and read the order
            # back, so the caller confirms exactly what they hear.
            dropped = state.pending.medicine_name or (
                state.pending.candidates[0].medicine_name if state.pending.candidates else "")
            state.pending = None
            draft = self._show_summary(voice, state, language)
            return replace(draft, assistant_text=_text(
                f"{dropped} तय नहीं हुई, इसलिए नहीं जोड़ी। ", f"{dropped} was not decided, so it was not added. ", language,
            ) + draft.assistant_text) if dropped else draft

        order_session = voice.order_session
        if (
            voice.status == CONFIRMED
            or order_session.status == SessionStatus.CONFIRMED.value
        ):
            order = self._existing_order(order_session)
            if order is not None:
                return self._already_confirmed(order, language)
            return TurnDraft(
                intent=VoiceIntent.CONFIRM_ORDER,
                language=language,
                assistant_text=_text(
                    "यह ऑर्डर पहले ही कन्फर्म हो चुका है।",
                    "This order is already confirmed.",
                    language,
                ),
            )

        if state.summary_digest is None or not state.guard.can_confirm(state.summary_digest):
            return self._show_summary(voice, state, language)

        summary = self.orders.get_summary(order_session.session_id)
        if not summary.can_confirm or not summary.confirmation_token:
            state.summary_digest = None
            return TurnDraft(
                intent=VoiceIntent.SHOW_SUMMARY,
                language=language,
                assistant_text=_text(
                    "ऑर्डर अभी कन्फर्म नहीं हो सकता क्योंकि ड्राफ्ट खाली है या सत्र सक्रिय नहीं है।",
                    "The order cannot be confirmed because the draft is empty or the session is not active.",
                    language,
                ),
            )
        if summary.summary_digest != state.summary_digest:
            state.summary_digest = summary.summary_digest
            state.guard.summary_presented(summary.summary_digest)
            safe_summary = self._safe_summary(summary, language)
            return TurnDraft(
                intent=VoiceIntent.SHOW_SUMMARY,
                language=language,
                assistant_text=_text(
                    "समीक्षा के बाद ऑर्डर बदल गया है। कृपया नया सारांश देखें और फिर कन्फर्म कहें। ",
                    "The order changed after your review. Please review the new summary, then confirm again. ",
                    language,
                )
                + self._summary_text(summary, language),
                order_summary=safe_summary,
            )

        try:
            order, _ = self.orders.confirm_order(
                order_session.session_id,
                OrderConfirmationRequest(
                    confirmation_token=summary.confirmation_token,
                    confirmation_source=ORDER_CONFIRMATION_SOURCE,
                    explicit_confirmation=True,
                ),
            )
        except OrderError as exc:
            if exc.status_code != 409:
                raise
            state.summary_digest = None
            return TurnDraft(
                intent=VoiceIntent.SHOW_SUMMARY,
                language=language,
                assistant_text=_text(
                    "ऑर्डर की स्थिति बदल गई है। कृपया सारांश दोबारा देखें और फिर कन्फर्म करें।",
                    "The order state changed. Please review the summary again, then confirm.",
                    language,
                ),
            )

        voice.status = CONFIRMED
        voice.ended_at = voice.ended_at or utc_now()
        state.pending = None
        state.summary_digest = None
        return TurnDraft(
            intent=VoiceIntent.CONFIRM_ORDER,
            language=language,
            assistant_text=CONFIRMATION_RESPONSE.get(language, CONFIRMATION_RESPONSE["hi"]),
            order=order,
        )

    def _handle_cancel(
        self,
        voice: VoiceSession,
        state: VoiceState,
        language: str,
    ) -> TurnDraft:
        order_session = voice.order_session
        if (
            voice.status == CANCELLED
            or order_session.status == SessionStatus.CANCELLED.value
        ):
            return TurnDraft(
                intent=VoiceIntent.CANCEL_ORDER,
                language=language,
                assistant_text=_text(
                    "यह ऑर्डर पहले ही रद्द है।",
                    "This order is already cancelled.",
                    language,
                ),
            )
        if (
            voice.status == CONFIRMED
            or order_session.status == SessionStatus.CONFIRMED.value
        ):
            return TurnDraft(
                intent=VoiceIntent.CANCEL_ORDER,
                language=language,
                assistant_text=_text(
                    "यह ऑर्डर कन्फर्म हो चुका है और अब रद्द नहीं किया जा सकता।",
                    "This order is already confirmed and cannot be cancelled here.",
                    language,
                ),
            )

        self.orders.cancel_session(order_session.session_id)
        voice.status = CANCELLED
        voice.ended_at = voice.ended_at or utc_now()
        state.pending = None
        state.summary_digest = None
        return TurnDraft(
            intent=VoiceIntent.CANCEL_ORDER,
            language=language,
            assistant_text=_text(
                "ऑर्डर रद्द कर दिया गया है। कोई ऑर्डर नहीं भेजा जाएगा।",
                "The order has been cancelled. No order will be sent.",
                language,
            ),
        )

    def _handle_end(
        self,
        voice: VoiceSession,
        state: VoiceState,
        language: str,
    ) -> TurnDraft:
        if voice.status == ENDED:
            return TurnDraft(
                intent=VoiceIntent.END_CALL,
                language=language,
                assistant_text=_text(
                    "कॉल पहले ही समाप्त है।",
                    "The voice session has already ended.",
                    language,
                ),
            )
        if voice.status == ACTIVE:
            try:
                self.orders.cancel_session(
                    voice.order_session.session_id
                )
            except OrderError:
                pass
            voice.status = ENDED
        voice.ended_at = voice.ended_at or utc_now()
        state.pending = None
        state.summary_digest = None
        return TurnDraft(
            intent=VoiceIntent.END_CALL,
            language=language,
            assistant_text=_text(
                "कॉल समाप्त कर रहा हूँ। धन्यवाद।",
                "Ending the call. Thank you.",
                language,
            ),
        )

    def _handle_help(
        self, state: VoiceState, language: str
    ) -> TurnDraft:
        pending_note = ""
        if state.pending is not None:
            pending_note = _text(
                " पहले लंबित दवा विकल्प या मात्रा पूरी करें।",
                " Please finish the pending medicine choice or quantity first.",
                language,
            )
        return TurnDraft(
            intent=VoiceIntent.HELP,
            language=language,
            assistant_text=_text(
                "मैं दवा जोड़ सकता हूँ, मात्रा बदल सकता हूँ, आइटम हटा सकता हूँ, सारांश दिखा सकता हूँ, और स्पष्ट पुष्टि के बाद ऑर्डर कन्फर्म कर सकता हूँ। उदाहरण: ब्रूफेन दो स्ट्रिप जोड़ो।",
                "I can add medicines, change quantities, remove items, show a summary, and confirm an order after explicit approval. Example: add two strips of BRUFEN.",
                language,
            )
            + pending_note,
        )

    def _select_candidate(
        self,
        pending: VoicePendingState,
        text: str,
    ) -> MedicineMatchCandidate | None:
        spoken = self._selection_attributes(text, pending.candidates)
        candidates = [
            candidate for candidate in pending.candidates
            if strictly_matches(candidate, spoken)
        ]
        medicine_id = contains_medicine_id(text)
        if medicine_id is not None:
            for candidate in candidates:
                if candidate.medicine_id == medicine_id:
                    return candidate
            return None

        fuzzy = pending.match_status != "NAME_HEARD" and any(
            candidate.match_type == "FUZZY_SUGGESTION"
            for candidate in candidates
        ) and len({normalize_text(c.medicine_name) for c in pending.candidates}) > 1
        explicit_name = [
            candidate
            for candidate in candidates
            if self._mentions_candidate_name(text, candidate)
        ]
        strength_tokens = self._selection_strengths(text, pending.candidates)

        strength_selected = self._select_candidate_from_strength(
            candidates, text
        )
        if strength_selected is not None:
            if fuzzy and not explicit_name:
                return None
            return strength_selected

        if fuzzy:
            if len(explicit_name) == 1:
                return explicit_name[0]
            if len(explicit_name) > 1 and strength_tokens:
                matching = [
                    candidate
                    for candidate in explicit_name
                    if strength_tokens
                    & description_strength_tokens(candidate.description)
                ]
                if len(matching) == 1:
                    return matching[0]
            return None

        word_selected = self._select_candidate_from_words(pending.candidates, text)
        if word_selected is not None and strictly_matches(word_selected, spoken):
            return word_selected
        form_selected = self._select_candidate_by_form(pending.candidates, text)
        if form_selected is not None:
            return form_selected
        if len(explicit_name) == 1:
            return explicit_name[0]
        ordinal = extract_ordinal(text)
        if ordinal is not None and 1 <= ordinal <= len(pending.candidates):
            ordinal_candidate = pending.candidates[ordinal - 1]
            if strictly_matches(ordinal_candidate, spoken):
                return ordinal_candidate
        return None

    def _select_candidate_from_words(
        self,
        candidates: list[MedicineMatchCandidate],
        text: str,
    ) -> MedicineMatchCandidate | None:
        """Pick a variant by a word only its description has: "mixed fruit",
        "plus" or "mint" for the three CREMAFFIN syrups."""
        from rapidfuzz import fuzz

        spoken = {fold_latin(t) for t in normalize_text(text).split() if len(t) >= 3}
        if not spoken or len(candidates) < 2:
            return None
        words = [
            {t for t in normalize_text(c.description or "").split() if t.isalpha() and len(t) >= 3}
            for c in candidates
        ]
        matches = []
        for index, own in enumerate(words):
            others = set().union(*(w for j, w in enumerate(words) if j != index))
            distinct = own - others
            if any(
                token == word or (len(word) >= 4 and fuzz.ratio(token, word) >= 80)
                or (len(phonetic_key(word)) >= 2 and phonetic_key(token) == phonetic_key(word))
                for token in spoken for word in distinct
            ):
                matches.append(candidates[index])
        return matches[0] if len(matches) == 1 else None

    def _exact_name_with_strength(
        self,
        mentioned: list[MedicineMatchCandidate],
        query: str,
        text: str,
    ) -> MedicineMatchCandidate | None:
        """Live call: "brufan, 200MG, 15S, 2-strip file". The name is an exact
        catalogue alias and the strength is spoken in digits; one stray word
        ("file") must not throw away the strength. Garbled strengths have no
        digits and still need an explicit choice."""
        if len({normalize_text(c.medicine_name) for c in mentioned}) != 1:
            return None
        name = normalize_text(mentioned[0].medicine_name)
        names = {name} | {alias for alias, target in self.matching._aliases().items() if target == name}
        tokens = normalize_text(query).split()
        known = set()
        for phrase in names:
            parts = phrase.split()
            for index in range(len(tokens) - len(parts) + 1):
                if tokens[index:index + len(parts)] == parts:
                    known.update(range(index, index + len(parts)))
        if not known or len(tokens) - len(known) > 1:
            return None
        return self._select_candidate_from_strength(mentioned, text)

    def _select_candidate_from_strength(
        self,
        candidates: list[MedicineMatchCandidate],
        text: str,
    ) -> MedicineMatchCandidate | None:
        strength_tokens = self._selection_strengths(text, candidates)
        if not strength_tokens:
            return None
        spoken = attributes_from_text(text, strengths=strength_tokens)
        matches = [
            candidate
            for candidate in candidates
            if strictly_matches(candidate, spoken)
            and strength_tokens
            & description_strength_tokens(candidate.description)
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def _mentions_candidate_name(
        self, text: str, candidate: MedicineMatchCandidate
    ) -> bool:
        normalized_text = normalize_text(text)
        normalized_name = normalize_text(candidate.medicine_name)
        if not normalized_name:
            return False
        text_tokens = normalized_text.split()
        names = [normalized_name] + [alias for alias, target in self.matching._aliases().items() if target == normalized_name]
        return any(text_tokens[index:index+len(name.split())] == name.split()
                   for name in names for index in range(len(text_tokens)-len(name.split())+1))

    def _resolve_item(
        self,
        voice: VoiceSession,
        state: VoiceState,
        text: str,
        language: str,
    ) -> tuple[OrderItem | None, str | None]:
        items = sorted(
            voice.order_session.items, key=lambda item: item.id or 0
        )
        if not items:
            return (
                None,
                _text(
                    "ऑर्डर में अभी कोई आइटम नहीं है।",
                    "There are no items in the order yet.",
                    language,
                ),
            )

        medicine_id = contains_medicine_id(text)
        if medicine_id is not None:
            for item in items:
                if item.medicine_id == medicine_id:
                    return item, None
            return None, "That medicine is not in this draft."

        ordinal = extract_ordinal(text)
        if ordinal is not None and 1 <= ordinal <= len(items):
            return items[ordinal - 1], None

        if mentions_last_item(text):
            if state.last_item_id is not None:
                for item in items:
                    if item.id == state.last_item_id:
                        return item, None
            return items[-1], None

        # Spoken names are read the same way as when adding (aliases, "DOLO 650"
        # for "DOLO-650", fuzzy catalogue match). Live check 2026-12-07: "डोलो
        # हटा दो" matched no cart name and removed the LAST item (DIGENE).
        normalized_text = normalize_text(self._correction_input(voice, text)[1])
        name_matches = []
        for item in items:
            medicine_name = (
                item.medicine.medicine_name
                if item.medicine is not None
                else item.medicine_id
            )
            normalized_name = normalize_text(medicine_name)
            if normalized_name and normalized_name in normalized_text:
                name_matches.append(item)
        mentioned = {normalize_text(c.medicine_name) for c in self.matching.suggestions_from_utterance(text)}
        if not name_matches and mentioned:
            name_matches = [item for item in items if item.medicine is not None
                            and normalize_text(item.medicine.medicine_name) in mentioned]
        if len(name_matches) > 1:
            # "ब्रूफेन 400 हटा दो" with BRUFEN 200 and 400 in the order.
            said = extract_strength_tokens(text)
            by_strength = [item for item in name_matches if said and said & description_strength_tokens(
                f"{item.medicine.medicine_name} {item.medicine.description or ''}")]
            if len(by_strength) == 1:
                name_matches = by_strength
        if len(name_matches) == 1:
            return name_matches[0], None
        if not name_matches and mentioned:
            # A medicine was named that is not in the order: never fall back
            # to the last item.
            names = ", ".join(sorted(name.upper() for name in mentioned))
            return (
                None,
                _text(
                    f"{names} आपके ऑर्डर में नहीं है। कौन सी दवा बदलनी या हटानी है?",
                    f"{names} is not in your order. Which item should I change or remove?",
                    language,
                ),
            )
        if len(name_matches) > 1:
            return (
                None,
                _text(
                    "एक से अधिक आइटम मेल खाते हैं। कृपया आइटम नंबर बताएं।",
                    "More than one item matches. Please specify the item number.",
                    language,
                ),
            )

        if len(items) == 1:
            return items[0], None
        if state.last_item_id is not None:
            for item in items:
                if item.id == state.last_item_id:
                    return item, None
        return (
            None,
            _text(
                "कृपया बताएं कि कौन सा आइटम बदलना या हटाना है, जैसे आइटम दो या आखिरी आइटम।",
                "Please specify which item to change or remove, for example item two or the last item.",
                language,
            ),
        )

    def _family_members(self, candidates) -> tuple[str, list[MedicineMatchCandidate]] | None:
        """Every catalogue line of the one brand the candidates share:
        AMLODAC -> AMLODAC-10, -5, -AT, -CH, -D, -M 50."""
        heads = {normalize_text(c.medicine_name).split()[0] for c in candidates if normalize_text(c.medicine_name)}
        if len(heads) != 1:
            return None
        head = heads.pop()
        members = [
            MedicineMatchCandidate(medicine_id=m.medicine_id, medicine_name=m.medicine_name,
                                   description=m.description, match_type="FUZZY_SUGGESTION")
            for m in sorted(self.matching.repository.list_all_active(), key=lambda m: m.medicine_id)
            if normalize_text(m.medicine_name).split()[:1] == [head]
        ]
        return head, members

    def _brand_family(self, candidates) -> list[MedicineMatchCandidate] | None:
        found = self._family_members(candidates)
        if found is None:
            return None
        _, members = found
        ids = {m.medicine_id for m in members}
        if not 2 <= len(members) <= 8 or not all(c.medicine_id in ids for c in candidates):
            return None
        if len(members) <= len(candidates):
            return None  # nothing was left out of the question
        if len({normalize_text(m.medicine_name) for m in members}) < len(members):
            return None  # same name, different packs: the usual variant question
        return members

    @staticmethod
    def _variant_suffix(name: str) -> str:
        words = normalize_text(name).split()[1:]
        return " ".join(words)

    def _family_prompt(self, family, language: str) -> str:
        brand = normalize_text(family[0].medicine_name).split()[0].upper()
        tails = [self._variant_suffix(m.medicine_name).upper() or brand for m in family]
        listed = ", ".join(tails[:-1]) + _text(" या ", " or ", language) + tails[-1]
        return _text(f"{brand} में कौन सी चाहिए: {listed}? आप पहली, दूसरी भी बोल सकते हैं।",
                     f"Which {brand} do you want: {listed}? You can also say first or second.", language)

    _LETTER_NAMES = {
        "ए": "a", "बी": "b", "सी": "c", "डी": "d", "ई": "e", "एफ": "f", "जी": "g", "एच": "h",
        "आई": "i", "जे": "j", "एल": "l", "एम": "m", "एन": "n", "ओ": "o", "पी": "p", "आर": "r",
        "एस": "s", "टी": "t", "यू": "u", "वी": "v", "एक्स": "x", "जेड": "z",
        "एटी": "at", "सीएच": "ch", "सीवी": "cv", "डीएम": "dm", "पीडी": "pd", "केटी": "kt", "एलपी": "lp",
    }

    _VARIANT_WORDS = ("gold", "ultra", "footcare", "liquigel", "max", "plus", "forte")

    def _said_variants(self, text: str) -> set[str]:
        words = set(normalize_text(text).split())
        said = {w for w in self._VARIANT_WORDS if w in words}
        said |= {latin for spoken, latin in SPOKEN_BRAND_WORDS.items()
                 if latin in self._VARIANT_WORDS and re.search(rf"(?<!\S){re.escape(spoken)}(?!\S)", text)}
        return said

    def _keep_said_variant(self, candidates, text: str):
        """Only the lines of the brand that carry every variant word the
        caller said (GOLD, ULTRA, MAX...). Lines of the same brand missing
        from the list are brought in, so ATORVA 20 heard as a guess becomes
        ATORVA GOLD 20 when "गोल्ड" was said. No variant word: unchanged."""
        said = self._said_variants(text)
        if not candidates or not said:
            return candidates
        heads = {normalize_text(c.medicine_name).split()[0] for c in candidates if normalize_text(c.medicine_name)}
        pool = {c.medicine_id: c for c in candidates}
        for m in self.medicine_repository.list_all_active():
            words = normalize_text(m.medicine_name).split()
            if words and words[0] in heads and m.medicine_id not in pool:
                pool[m.medicine_id] = MedicineMatchCandidate(
                    medicine_id=m.medicine_id, medicine_name=m.medicine_name,
                    description=m.description, match_type="FUZZY_SUGGESTION")
        kept = [c for c in pool.values() if said <= set(normalize_text(c.medicine_name).split())]
        return kept or candidates

    def _plain_strength_pick(self, text: str, candidates) -> MedicineMatchCandidate | None:
        """Live call 2026-12-12: "20 के 5 पत्ते" to the ATORVA list fits ATORVA 20
        and ATORVA GOLD 20. No variant word was said, so it is the plain one."""
        if len(candidates) < 2 or self._said_variants(text):
            return None
        spoken = self._selection_attributes(text, candidates)
        if not spoken.strengths:
            return None
        fitting = [c for c in candidates if strictly_matches(c, spoken)]
        if len(fitting) < 2:
            return None
        base = min((brand_key(c.medicine_name) for c in candidates), key=len)
        plain = [c for c in fitting if brand_key(c.medicine_name) == base]
        return plain[0] if len(plain) == 1 else None

    def _said_variant_pick(self, text: str, candidates) -> MedicineMatchCandidate | None:
        """The one open choice that has the variant word said and fits the
        strength said ("गोल्ड 20" among ATORVA and ATORVA GOLD lines)."""
        said = self._said_variants(text)
        if not said or len(candidates) < 2:
            return None
        kept = [c for c in candidates if said <= set(normalize_text(c.medicine_name).split())]
        if not kept or len(kept) == len(candidates):
            return None
        if len(kept) > 1:
            spoken = self._selection_attributes(text, kept)
            if not spoken.strengths:
                return None
            kept = [c for c in kept if strictly_matches(c, spoken)]
        return kept[0] if len(kept) == 1 else None

    def _variant_letters_pick(self, text: str, candidates) -> MedicineMatchCandidate | None:
        """A variant named by its letters, from the whole brand family. Only an
        exact, single match is taken; anything else keeps the question."""
        found = self._family_members(candidates)
        if found is None:
            return None
        _, members = found
        tokens = normalize_text(text).split()
        letters, run = [], ""
        for token in tokens:
            latin = self._LETTER_NAMES.get(token)
            if latin is None and re.fullmatch(r"[a-z]{1,2}", token):
                latin = token
            if latin is not None:
                run += latin
            elif run:
                letters.append(run)
                run = ""
        if run:
            letters.append(run)
        if len(letters) != 1:
            return None
        spoken = letters[0]
        digits = {t for t in tokens if t.isdigit()}

        def lettered(member):
            return "".join(w for w in self._variant_suffix(member.medicine_name).split() if w.isalpha())

        for wanted in (spoken, {"ph": "ch"}.get(spoken)):
            if not wanted:
                continue
            hits = [m for m in members if lettered(m) == wanted]
            if len(hits) > 1 and digits:
                hits = [m for m in hits if digits & set(self._variant_suffix(m.medicine_name).split())]
            if len(hits) == 1:
                return hits[0]
            if hits:
                return None
        return None

    def _candidate_prompt(
        self,
        candidates: list[MedicineMatchCandidate],
        language: str,
        *,
        fuzzy: bool,
    ) -> str:
        options = self._format_candidates(candidates)
        if fuzzy and len({normalize_text(c.medicine_name) for c in candidates}) > 1:
            return _text(
                "इनमें से कौन सी दवा? नाम या नंबर बोलिए: ",
                "Which of these? Say the name or the number: ",
                language,
            ) + options
        return self._variant_question(candidates, language)

    def _candidate_retry_prompt(
        self,
        pending: VoicePendingState,
        language: str,
    ) -> str:
        if pending.match_status == "NAMES_HEARD":
            names = list(dict.fromkeys(c.medicine_name for c in pending.candidates))
            return self._which_medicine_prompt(names, language)
        if pending.match_status == "STRENGTH_GUESS":
            return self._strength_guess_question(pending, language)
        fuzzy = pending.match_status == "NOT_FOUND"
        if fuzzy and len({normalize_text(c.medicine_name) for c in pending.candidates}) > 1:
            return _text(
                "इनमें से कौन सी दवा? नाम या नंबर बोलिए: ",
                "Which of these? Say the name or the number: ",
                language,
            ) + self._format_candidates(pending.candidates)
        return self._variant_question(pending.candidates, language) + _text(
            " आप पहला या दूसरा भी बोल सकते हैं।",
            " You can also say first or second.",
            language,
        )

    def _format_candidates(
        self, candidates: list[MedicineMatchCandidate]
    ) -> str:
        return " ".join(
            f"{index}) {spoken_name(candidate, alternatives=candidates)}"
            for index, candidate in enumerate(candidates, start=1)
        )

    def _quantity_retry_prompt(self, candidate, unit, retries: int, language: str) -> str:
        label = spoken_name(candidate)
        unit = unit or default_unit_for(candidate.description)
        if unit is None:
            return _text(
                f"माफ़ कीजिए, साफ़ सुनाई नहीं दिया। {label} की मात्रा और इकाई बताएं, जैसे दो डिब्बे।",
                f"Sorry, I did not catch that. For {label}, please say the quantity and unit, for example two boxes.",
                language,
            )
        unit_hi = _unit_label(unit, "hi")
        unit_en = _PLURAL_EN[OrderUnit(unit).value]
        if retries == 1:
            return _text(
                f"माफ़ कीजिए, साफ़ सुनाई नहीं दिया। {label} की कितनी {unit_hi} चाहिए? बस संख्या बोलें, जैसे दो।",
                f"Sorry, I did not catch that. How many {unit_en} of {label}? Just say a number, like two. Please say the quantity.",
                language,
            )
        return _text(
            f"{label} के लिए बस संख्या बोलें, जैसे एक, दो या तीन। यह दवा नहीं चाहिए तो नहीं बोलें।",
            f"For {label}, just say a number such as one, two or three, or say no if you do not want it. Please say the quantity.",
            language,
        )

    def _repeat_quantity_text(self, language: str) -> str:
        return _text(
            "मात्रा स्पष्ट नहीं है। कृपया एक ही मात्रा दोबारा बताएं, जैसे पांच स्ट्रिप।",
            "The quantity was unclear. Please say one exact quantity again, for example five strips.",
            language,
        )

    def _quantity_prompt(
        self,
        candidate: MedicineMatchCandidate,
        quantity: int | None,
        unit: OrderUnit | None,
        language: str,
    ) -> str:
        label = spoken_name(candidate)
        if quantity is None and unit is None:
            natural = default_unit_for(candidate.description)
            if natural is not None:
                # "कितनी स्ट्रिप चाहिए?": a number alone is a full answer.
                return _text(
                    f"{label} की कितनी {_unit_label(natural, 'hi')} चाहिए?",
                    f"How many {_PLURAL_EN[OrderUnit(natural).value]} of {label}? Please say the quantity.",
                    language,
                )
            return _text(
                f"{label} के लिए मात्रा और इकाई बताएं, जैसे दो डिब्बे।",
                f"For {label}, please say the quantity and unit, for example two boxes.",
                language,
            )
        if unit is None:
            return _text(
                f"{label} की मात्रा {quantity} है। कृपया इकाई बताएं: टैबलेट, स्ट्रिप, बोतल, बॉक्स, या यूनिट।",
                f"The quantity for {label} is {quantity}. Please say the unit: tablet, strip, bottle, box, or unit.",
                language,
            )
        return _text(
            f"{label} की कितनी {_unit_label(unit, 'hi')} चाहिए?",
            f"How many {_PLURAL_EN[OrderUnit(unit).value]} of {label}? Please say the quantity.",
            language,
        )

    def _summary_text(
        self, summary: OrderSummaryRead, language: str
    ) -> str:
        if not summary.items:
            return _text(
                "आपका ऑर्डर अभी खाली है। कृपया पहले दवा जोड़ें।",
                "Your order is empty. Please add a medicine first.",
                language,
            )
        items = "; ".join(
            f"{index}) {spoken_name(item, alternatives=summary.items)} - "
            f"{item.quantity} {_unit_label(item.unit, language)}"
            for index, item in enumerate(summary.items, start=1)
        )
        if summary.can_confirm:
            return _text(
                f"कृपया दवा और मात्रा ध्यान से सुनें। आपके ऑर्डर में: {items}. सही हो तो कन्फर्म कहें।",
                f"Please listen to the medicine names and exact quantities. Your order has: {items}. If correct, say confirm.",
                language,
            )
        return _text(
            f"आपके ऑर्डर में: {items}. यह ऑर्डर अभी कन्फर्म नहीं हो सकता।",
            f"Your order has: {items}. This order cannot be confirmed yet.",
            language,
        )

    def _safe_summary(
        self, summary: OrderSummaryRead, language: str
    ) -> VoiceOrderSummaryRead:
        return VoiceOrderSummaryRead(
            status=summary.status,
            items=summary.items,
            line_item_count=summary.line_item_count,
            can_confirm=summary.can_confirm,
            message=self._summary_text(summary, language),
        )

    def _safe_summary_from_session(
        self, session: OrderSessionRead, language: str
    ) -> VoiceOrderSummaryRead:
        can_confirm = (
            session.status == SessionStatus.ACTIVE and bool(session.items)
        )
        message = _text(
            "ऑर्डर ड्राफ्ट में आइटम हैं।",
            "The order draft contains items.",
            language,
        )
        if not session.items:
            message = _text(
                "ऑर्डर ड्राफ्ट अभी खाली है।",
                "The order draft is empty.",
                language,
            )
        return VoiceOrderSummaryRead(
            status=session.status,
            items=session.items,
            line_item_count=len(session.items),
            can_confirm=can_confirm,
            message=message,
        )

    def _existing_order(self, order_session: OrderSession):
        order = self.order_repository.get_order_by_session_db_id(
            order_session.id
        )
        if order is None:
            return None
        return self.orders.get_order(order.order_id)

    def _already_confirmed(self, order, language: str) -> TurnDraft:
        return TurnDraft(
            intent=VoiceIntent.CONFIRM_ORDER,
            language=language,
            assistant_text=_text(
                "यह ऑर्डर पहले ही कन्फर्म हो चुका है।",
                "This order is already confirmed.",
                language,
            ),
            order=order,
        )

    def _find_added_item_id(
        self,
        session: OrderSessionRead,
        medicine_id: str,
        unit: OrderUnit,
    ) -> int | None:
        for item in session.items:
            if item.medicine_id == medicine_id and item.unit == unit:
                return item.id
        return None

    def _get_voice(
        self, public_voice_session_id: str, *, for_update: bool = False
    ) -> VoiceSession:
        voice = self.voice_repository.get_session(
            public_voice_session_id, for_update=for_update
        )
        if voice is None:
            raise VoiceError(404, "Voice session not found.")
        return voice

    def _require_active(self, voice: VoiceSession) -> None:
        if voice.status != ACTIVE:
            raise VoiceError(
                409,
                f"Voice session is not active ({voice.status}).",
            )

    def _sync_status(self, voice: VoiceSession) -> bool:
        if voice.status != ACTIVE:
            return False
        order_session = voice.order_session
        order_status = order_session.status
        if (
            order_status == SessionStatus.ACTIVE.value
            and _as_utc(voice.expires_at) <= utc_now()
        ):
            order_session.status = SessionStatus.EXPIRED.value
            order_session.confirmation_token_hash = None
            order_session.confirmation_digest = None
            order_session.confirmation_issued_at = None
            order_status = SessionStatus.EXPIRED.value
        elif (
            order_status == SessionStatus.ACTIVE.value
            and _as_utc(order_session.expires_at) <= utc_now()
        ):
            refreshed = self.orders.get_session(
                order_session.session_id
            )
            order_status = refreshed.status.value

        changed = False
        if order_status == SessionStatus.CONFIRMED.value:
            voice.status = CONFIRMED
            voice.ended_at = (
                voice.ended_at
                or order_session.confirmed_at
                or utc_now()
            )
            changed = True
        elif order_status == SessionStatus.CANCELLED.value:
            voice.status = CANCELLED
            voice.ended_at = voice.ended_at or utc_now()
            changed = True
        elif order_status == SessionStatus.EXPIRED.value:
            voice.status = EXPIRED
            voice.ended_at = voice.ended_at or utc_now()
            changed = True
        return changed

    def _load_state(self, voice: VoiceSession) -> VoiceState:
        try:
            state = VoiceState.model_validate_json(voice.state_json)
        except Exception:
            state = VoiceState(language=voice.language)
        if state.language not in {"hi", "en"}:
            state.language = "hi"
        return state

    def _serialize_session(self, voice: VoiceSession) -> VoiceSessionRead:
        language = voice.language if voice.language in {"hi", "en"} else "hi"
        if voice.status == ACTIVE and voice.turn_count == 0:
            message = initial_greeting_text(language)
        elif voice.status == CONFIRMED:
            message = _text(
                "ऑर्डर कन्फर्म है।",
                "The order is confirmed.",
                language,
            )
        elif voice.status == CANCELLED:
            message = _text(
                "ऑर्डर रद्द है।",
                "The order is cancelled.",
                language,
            )
        elif voice.status == ENDED:
            message = _text(
                "वॉइस सेशन समाप्त है।",
                "The voice session has ended.",
                language,
            )
        elif voice.status == EXPIRED:
            message = _text(
                "वॉइस सेशन समाप्त हो गया है।",
                "The voice session has expired.",
                language,
            )
        else:
            message = _text(
                "वॉइस सेशन सक्रिय है।",
                "The voice session is active.",
                language,
            )
        return VoiceSessionRead(
            voice_session_id=voice.voice_session_id,
            order_session_id=voice.order_session.session_id,
            status=voice.status,
            language=language,
            turn_count=voice.turn_count,
            created_at=voice.created_at,
            updated_at=voice.updated_at,
            expires_at=voice.expires_at,
            ended_at=voice.ended_at,
            message=message,
        )

    def _turn_response(
        self,
        voice: VoiceSession,
        draft: TurnDraft,
        *,
        tts_audio: VoiceTTSRead | None,
        tts_error: str | None,
    ) -> VoiceTurnResponse:
        return VoiceTurnResponse(
            voice_session_id=voice.voice_session_id,
            order_session_id=voice.order_session.session_id,
            status=voice.status,
            intent=draft.intent,
            language=draft.language,
            assistant_text=draft.assistant_text,
            candidates=[
                VoiceCandidateRead(
                    ordinal=index,
                    medicine_id=candidate.medicine_id,
                    medicine_name=candidate.medicine_name,
                    description=candidate.description,
                    match_type=candidate.match_type,
                )
                for index, candidate in enumerate(
                    draft.candidates, start=1
                )
            ],
            order_summary=draft.order_summary,
            order=draft.order,
            tts=tts_audio,
            tts_error=tts_error,
        )

    def _maybe_synthesize(
        self, text: str, language: str, speak: bool
    ) -> tuple[VoiceTTSRead | None, str | None]:
        if not speak:
            return None, None
        if not self.settings.voice_tts_enabled:
            return None, "Speech synthesis is disabled."
        try:
            tts = self._tts
            if tts is None:
                tts = build_tts(self.settings)
                self._tts = tts
            if tts is None:
                return None, "Speech synthesis is unavailable."
            from app.services.telephony.speech import synthesize_full
            audio: SynthesizedAudio = synthesize_full(
                tts, text, language, self.settings.voice_max_tts_chars
            )
        except VoiceError as exc:
            logger.warning("Speech synthesis unavailable: %s", exc.detail)
            return None, exc.detail
        except Exception as exc:
            logger.warning(
                "Speech synthesis failed: %s", exc.__class__.__name__
            )
            return None, "Speech synthesis failed."
        return (
            VoiceTTSRead(
                audio_base64=base64.b64encode(audio.data).decode("ascii"),
                sample_rate=audio.sample_rate,
                voice=audio.voice,
            ),
            None,
        )

    def _get_stt(self) -> SpeechToText:
        if self._stt is None:
            self._stt = build_stt(self.settings)
        from app.services.voice.stt import FasterWhisperSTT
        from app.services.voice.sarvam_stt import SarvamSTT
        if isinstance(self._stt, (FasterWhisperSTT, SarvamSTT)):
            active = self.medicine_repository.list_all_active()
            names = sorted({m.medicine_name for m in active})
            if isinstance(self._stt, SarvamSTT):
                from app.services.voice.sarvam_stt import catalogue_keyterms
                self._stt.set_keyterms(catalogue_keyterms(
                    sorted((m.medicine_name, m.description) for m in active)))
            canonical = {normalize_text(name) for name in names}
            aliases = [alias for alias, target in self.matching._aliases().items() if target in canonical]
            self._stt.set_vocabulary(names + aliases)
        return self._stt

    def _tts_files_available(self) -> bool:
        from pathlib import Path

        return (
            Path(self.settings.kokoro_model_path).is_file()
            and Path(self.settings.kokoro_voices_path).is_file()
        )

    def _validate_audio(
        self, audio_bytes: bytes, content_type: str | None
    ) -> None:
        if not audio_bytes:
            raise VoiceError(400, "Audio file is empty.")
        if len(audio_bytes) > self.settings.voice_max_audio_bytes:
            raise VoiceError(
                413,
                "Audio file is too large. Maximum size is "
                f"{self.settings.voice_max_audio_bytes} bytes.",
            )
        if content_type:
            normalized = content_type.lower()
            allowed = normalized.startswith("audio/") or normalized in {
                "application/octet-stream",
                "video/webm",
                "video/mp4",
            }
            if not allowed:
                raise VoiceError(
                    400,
                    "Unsupported audio content type. Please upload webm, wav, ogg, or mp4 audio.",
                )

    def _ensure_enabled(self) -> None:
        if not self.settings.voice_enabled:
            raise VoiceError(503, "Voice features are disabled.")
