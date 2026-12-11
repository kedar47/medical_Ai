"""Read a caller's answer to an open question with Sarvam's chat model.

The agent asked "BRUFEN 200MG, 400MG या 600MG?" and the caller said something
the word lists do not cover ("चार सौ वाली तीन पत्ता", "वो सीएच वाली दे दो",
"रहने दो ये वाली"). The model only classifies the answer: which numbered
option, a yes/no, skip, repeat, or a new medicine. It never sees or returns a
medicine ID, and VoiceService checks every answer against the caller's own
words before acting on it. Any failure (network, timeout, bad JSON) returns
None and the rule-based path takes the turn unchanged.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

import httpx

from app.core.config import Settings
from app.services.voice.order_extractor import SARVAM_CHAT_URL, _FENCE

logger = logging.getLogger(__name__)

INTENTS = {"PICK", "YES", "NO", "SKIP", "DONE", "REPEAT", "NEW", "OTHER"}
UNITS = {"STRIP", "BOTTLE", "BOX"}

_SYSTEM = (
    "You read one turn of a Hindi/English pharmacy phone call (speech-to-text, may be misspelt). "
    "The agent just asked QUESTION with numbered OPTIONS. Classify the caller's reply. JSON only: "
    '{"intent":"PICK|YES|NO|SKIP|DONE|REPEAT|NEW|OTHER","option":int|null,"qty":int|null,'
    '"unit":"STRIP|BOTTLE|BOX|null"}. '
    "PICK: caller chose one option (by number, ordinal, or its strength/size); option is its number. "
    "YES/NO: answer to a yes/no question. SKIP: drop this medicine. DONE: nothing more to order. "
    "REPEAT: wants the order read again. NEW: names a different medicine. OTHER: noise or unclear. "
    "qty: only a count the caller said for that item (not a strength or size), else null. Never guess."
)


@dataclass(frozen=True)
class TurnReading:
    intent: str
    option: int | None = None
    qty: int | None = None
    unit: str | None = None


def reading_from(data, option_count: int) -> TurnReading | None:
    """A well-formed reading, or None. Range checks only; meaning checks are the caller's."""
    if not isinstance(data, dict) or data.get("intent") not in INTENTS:
        return None
    option, qty, unit = data.get("option"), data.get("qty"), data.get("unit")
    option = option if isinstance(option, int) and not isinstance(option, bool) and 1 <= option <= option_count else None
    if data["intent"] == "PICK" and option is None:
        return None
    qty = qty if isinstance(qty, int) and not isinstance(qty, bool) and 1 <= qty <= 99 else None
    unit = unit if unit in UNITS else None
    return TurnReading(data["intent"], option, qty, unit)


_SHARED_CLIENT: httpx.Client | None = None


def _shared_client() -> httpx.Client:
    """One kept-alive connection to Sarvam: a new TLS handshake every turn
    cost about 0.5-1 s on live replays."""
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None:
        _SHARED_CLIENT = httpx.Client()
    return _SHARED_CLIENT


class SarvamTurnReader:
    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self.settings = settings
        self._client = client

    def read(self, question: str, options: list[str], text: str) -> TurnReading | None:
        started = time.perf_counter()
        user = (f"QUESTION: {question}\nOPTIONS: "
                + "; ".join(f"{n}. {label}" for n, label in enumerate(options, 1))
                + f"\nCALLER: {text}")
        timeout = self.settings.voice_turn_reader_timeout_seconds
        try:
            client = self._client or _shared_client()
            response = client.post(
                SARVAM_CHAT_URL,
                headers={"api-subscription-key": self.settings.sarvam_api_key},
                json={
                    "model": self.settings.sarvam_llm_model,
                    "messages": [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user}],
                    "temperature": 0,
                    "max_tokens": 80,
                },
                timeout=timeout,
            )
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"] or ""
            data = json.loads(_FENCE.sub("", content.strip()))
        except Exception as exc:  # network, timeout, bad JSON: the rules take the turn
            logger.warning("voice.reader.failed reason=%s ms=%s", type(exc).__name__,
                           round((time.perf_counter() - started) * 1000))
            return None
        reading = reading_from(data, len(options))
        logger.info("voice.reader.done intent=%s option=%s qty=%s valid=%s ms=%s",
                    data.get("intent") if isinstance(data, dict) else None,
                    reading.option if reading else None, reading.qty if reading else None,
                    reading is not None, round((time.perf_counter() - started) * 1000))
        return reading


def build_turn_reader(settings: Settings) -> SarvamTurnReader | None:
    if settings.voice_turn_reader == "sarvam" and settings.sarvam_api_key:
        return SarvamTurnReader(settings)
    return None
