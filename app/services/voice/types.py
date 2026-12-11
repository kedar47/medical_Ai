from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.core.enums import OrderUnit, VoiceIntent
from app.schemas.matching import MedicineMatchCandidate
from app.schemas.order import OrderRead
from app.services.voice.confirmation_guard import ConfirmationGuard
from app.schemas.voice import VoiceOrderSummaryRead


class VoicePendingState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["quantity", "candidate"]
    medicine_id: str | None = None
    medicine_name: str | None = None
    description: str | None = None
    quantity: int | None = Field(default=None, gt=0)
    unit: OrderUnit | None = None
    candidates: list[MedicineMatchCandidate] = Field(default_factory=list)
    requested_text: str | None = None
    # Unclear answers to this question so far; after three the agent stops
    # asking it and asks for the medicine name again (no endless loop).
    retries: int = Field(default=0, ge=0)
    # The question as first worded ("VALENTAS 200 हमारी लिस्ट में नहीं है।
    # VALENTAS 100MG चाहिए...?"), kept while it waits behind the rest of a list.
    prompt: str | None = None
    # The caller picked this variant from a question ("PAHELA"). If they
    # name another medicine before saying how many, it is kept and asked
    # again afterwards instead of being dropped.
    chosen: bool = False
    # Times this parked question was asked again after another medicine.
    resumed: int = Field(default=0, ge=0)
    # NAME_HEARD: an exact catalogue name was heard and only its variant is
    # open, so the caller may pick it by number, strength or flavour.
    match_status: Literal["CLARIFICATION_REQUIRED", "NOT_FOUND", "NAME_HEARD", "NAMES_HEARD", "STRENGTH_GUESS"] | None = None
    # NAMES_HEARD: two or more exact catalogue names were heard (often one
    # is Whisper echoing its hint); the caller picks one by saying its name.


class OrderRequest(BaseModel):
    """One medicine the caller asked for, from first mention to its outcome.

    ADDED: in the cart (medicine_id, quantity, unit). ASKING: the current
    question is about it. WAITING: its question is parked. SKIPPED: its
    question ended without an item (the caller declined or removed it).
    UNAVAILABLE: not in the list or not understood. Nothing said is dropped
    without one of these.
    """
    model_config = ConfigDict(extra="ignore")

    id: str
    spoken: str
    status: Literal["ADDED", "ASKING", "WAITING", "SKIPPED", "UNAVAILABLE"]
    options: list[str] = Field(default_factory=list)
    medicine_id: str | None = None
    medicine_name: str | None = None
    quantity: int | None = None
    unit: str | None = None
    # SKIPPED because the caller said so ("छोड़ दो", "नहीं"): not named again
    # in the read-back. A question that ended any other way is named.
    declined: bool = False


class VoiceState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pending: VoicePendingState | None = None
    last_item_id: int | None = None
    guard: ConfirmationGuard = Field(default_factory=ConfirmationGuard)
    summary_digest: str | None = None
    language: Literal["hi", "en"] = "hi"
    # Language the session started in. Phone calls keep speech recognition in
    # this language: Hindi-mode Whisper handles English speech, but
    # English-mode Whisper turns Hindi speech into unrelated English words.
    initial_language: Literal["hi", "en"] | None = None
    # Chosen medicines still waiting for a quantity (see chosen above).
    deferred: list[VoicePendingState] = Field(default_factory=list)
    # The rest of "कॉम्बिफ्लेम दो पत्ते और डिस्प्रिन एक पत्ता": one medicine at a time.
    queued: list[str] = Field(default_factory=list)
    # Questions about items of one spoken list (which variant, how many) that
    # wait while the rest of the list is added; asked one after another.
    open: list[VoicePendingState] = Field(default_factory=list)
    # The current question and the next ones asked as one yes/no question
    # ("A की 5 स्ट्रिप और B की 4 स्ट्रिप चाहिए?"): one "हाँ" adds them all.
    asked_together: int = 0
    # Medicines asked for but not found or not heard clearly; named before the
    # read-back so nothing is left out silently.
    unresolved: list[str] = Field(default_factory=list)
    # "... add karo, order confirm karo": read the order back once the new item is settled.
    confirm_after: bool = False
    # Times the caller was asked for their name (asked in the greeting).
    name_asks: int = 0
    # The previous reply, to keep a repeated "not found" short.
    last_reply: str = ""
    # Order collecting: the agent asked "क्या ऑर्डर पूरा हो गया?" in the last
    # reply. Only then is a plain "हाँ" the end of the order (read-back).
    completion_asked: bool = False
    # The order as last read back. While it is unchanged the caller has heard
    # the whole order, so a "हाँ" is about the read-back, not dictation.
    read_back_digest: str | None = None
    # Every medicine asked for in this call and what became of it.
    requests: list[OrderRequest] = Field(default_factory=list)
    # "एमलोडॉप ..." one sound away from AMLODAC: asked once ("क्या आप AMLODAC
    # बोल रहे हैं?"); the whole utterance waits here for the answer.
    brand_check: dict | None = None


class ParsedIntent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    intent: VoiceIntent = VoiceIntent.UNKNOWN
    language: Literal["hi", "en"] = "hi"
    medicine_query: str | None = None
    medicine_id: str | None = None
    quantity: int | None = Field(default=None, gt=0)
    unit: OrderUnit | None = None
    item_reference: str | None = None
    candidate_reference: str | None = None
    source: str = "deterministic"


@dataclass(frozen=True)
class TranscriptionResult:
    transcript: str
    language: str
    language_probability: float | None = None
    duration_seconds: float | None = None


@dataclass(frozen=True)
class SynthesizedAudio:
    data: bytes
    sample_rate: int
    voice: str


@dataclass
class TurnDraft:
    intent: VoiceIntent
    assistant_text: str
    language: Literal["hi", "en"]
    candidates: list[MedicineMatchCandidate] = field(default_factory=list)
    order_summary: VoiceOrderSummaryRead | None = None
    order: OrderRead | None = None


class SpeechToText(Protocol):
    def transcribe(
        self,
        audio_bytes: bytes,
        *,
        filename: str | None = None,
        language: str | None = None,
        allow_fallback: bool = True,
    ) -> TranscriptionResult: ...


class TextToSpeech(Protocol):
    def synthesize(self, text: str, *, language: str) -> SynthesizedAudio: ...


class IntentParser(Protocol):
    def parse(
        self,
        text: str,
        *,
        language: str,
        pending: VoicePendingState | None = None,
    ) -> ParsedIntent: ...
