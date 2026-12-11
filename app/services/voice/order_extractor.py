"""Split a whole spoken order into one piece per medicine with one Sarvam call.

The model only cuts the sentence; every piece must be the caller's own words.
Each piece ("ब्रूफेन 200 के तीन पत्ते") then goes through the normal matcher,
which reads the name, strength and count and asks when anything is not
certain. The model never picks a catalogue medicine or a count.
"""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata

import httpx

from app.core.config import Settings

logger = logging.getLogger(__name__)

SARVAM_CHAT_URL = "https://api.sarvam.ai/v1/chat/completions"

_SYSTEM = (
    "You split a pharmacy phone order (Hindi, English or mixed; speech-to-text, so names may be "
    "misspelt) into one piece per medicine. Reply with JSON only, no prose: "
    '{"items":[{"heard":str}]}. heard: the exact words the caller used for that one medicine, copied '
    "character for character from the text (name, strength, form, size and its own count and unit), "
    "in spoken order. Never correct, translate or add words. Leave out greetings, people's names "
    "and fillers such as 'मुझे', 'और', 'चाहिए', 'add कर दो'. No medicine asked for: "
    '{"items":[]}.'
)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$")
_FILLER_EDGE = re.compile(r"^[\s,.।]+|[\s,.।]+$")


_ZERO_WIDTH = re.compile("[\u200b-\u200d\u2060\ufeff]")


def _squash(text: str) -> str:
    # Same letters, different bytes: NFC and no zero-width marks before comparing.
    text = unicodedata.normalize("NFC", _ZERO_WIDTH.sub("", text))
    return " ".join(re.sub(r"[,।?!]", " ", text).split())


def pieces_from(items, text: str) -> list[str] | None:
    """The caller's own words per medicine, or None when any piece is not in the text.

    The model may only cut the sentence: a piece it reworded ("सरफाइजेशन"
    turned into a catalogue name) would let it choose a medicine, so the whole
    answer is thrown away and the rule-based splitter takes the turn.
    """
    spoken = _squash(text)
    pieces = []
    for item in items:
        heard = _FILLER_EDGE.sub("", _squash(str(item.get("heard") or "") if isinstance(item, dict) else ""))
        if not heard:
            continue
        if heard.casefold() not in spoken.casefold():
            logger.info("voice.extractor.piece_rejected piece_len=%s", len(heard))
            logger.debug("voice.extractor.piece_rejected piece=%r", heard)
            return None
        pieces.append(heard)
    return pieces


class SarvamOrderExtractor:
    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self.settings = settings
        self._client = client

    def extract(self, text: str) -> list[str] | None:
        """The caller's words for each medicine, or None when Sarvam fails."""
        started = time.perf_counter()
        try:
            client = self._client or httpx.Client(timeout=self.settings.sarvam_llm_timeout_seconds)
            response = client.post(
                SARVAM_CHAT_URL,
                headers={"api-subscription-key": self.settings.sarvam_api_key},
                json={
                    "model": self.settings.sarvam_llm_model,
                    "messages": [
                        {"role": "system", "content": _SYSTEM},
                        {"role": "user", "content": text},
                    ],
                    "temperature": 0,
                    "max_tokens": 400,
                },
                timeout=self.settings.sarvam_llm_timeout_seconds,
            )
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"] or ""
            items = json.loads(_FENCE.sub("", content.strip())).get("items")
        except Exception as exc:  # network, timeout, bad JSON: the rule-based path takes the turn
            logger.warning("voice.extractor.failed reason=%s ms=%s", type(exc).__name__,
                           round((time.perf_counter() - started) * 1000))
            return None
        if not isinstance(items, list):
            return None
        pieces = pieces_from(items, text)
        logger.info("voice.extractor.done items=%s rejected=%s ms=%s", len(pieces or []), pieces is None,
                    round((time.perf_counter() - started) * 1000))
        return pieces


def build_order_extractor(settings: Settings) -> SarvamOrderExtractor | None:
    if settings.voice_order_extractor == "sarvam" and settings.sarvam_api_key:
        return SarvamOrderExtractor(settings)
    return None
