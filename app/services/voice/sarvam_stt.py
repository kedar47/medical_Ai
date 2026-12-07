"""Sarvam AI speech-to-text, with the local Whisper engine as automatic backup.

Sarvam's Saarika models are trained for Indian languages, Hinglish and 8 kHz
telephone audio. On the demo's phone-quality test clips they returned the
exact words ("दो स्ट्रिप ब्रूफेन 400 चाहिए।") in about 0.4 s, where Whisper
small on the 2 vCPU server took ~2.5 s and often misheard medicine names.

Any Sarvam failure (network, timeout, quota, bad response) falls back to
Whisper for that utterance, so a call never breaks because of the provider.
The API key is read from settings (SARVAM_API_KEY) and never logged.
"""
import io
import json
import logging
import re
import wave

import httpx

from app.core.config import Settings
from app.core.exceptions import NoSpeechError
from app.services.voice.types import TranscriptionResult

logger = logging.getLogger(__name__)

SARVAM_STT_URL = "https://api.sarvam.ai/speech-to-text"
_PHONE_LIKE = re.compile(r"\d[\d\s-]{6,}\d")
# Sarvam limits for saaras:v4 keyterms (docs.sarvam.ai, speech-to-text).
MAX_KEYTERMS = 50
MAX_KEYTERM_CHARS = 64
_PACK_COUNT = re.compile(r"\b\d+\s*'?S\b", re.IGNORECASE)


def catalogue_keyterms(medicines) -> list[str]:
    """Keyterms from the active catalogue, (name, description) pairs.

    Every distinct name first; then, while room is left, name + strength /
    form for medicines sold in more than one variant ("DUPHALAC SYP 150ML"),
    the ones a caller must tell apart. Pack counts ("10'S") are dropped:
    they are never what a caller says, and an order count is never biased."""
    names: dict[str, list[str]] = {}
    for name, description in medicines:
        name = " ".join(str(name or "").split())
        if name:
            names.setdefault(name, []).append(" ".join(_PACK_COUNT.sub(" ", str(description or "")).split()))
    terms = [name[:MAX_KEYTERM_CHARS] for name in names]
    for name, descriptions in names.items():
        if len(descriptions) < 2:
            continue
        for description in descriptions:
            if description:
                terms.append(f"{name} {description}"[:MAX_KEYTERM_CHARS])
    return list(dict.fromkeys(terms))[:MAX_KEYTERMS]


def _duration_seconds(audio_bytes: bytes) -> float:
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as reader:
            return reader.getnframes() / float(reader.getframerate())
    except Exception:
        return 0.0


def redact(text: str) -> str:
    """Phone-number-like digit runs never reach the logs."""
    return _PHONE_LIKE.sub("<digits>", text)


class SarvamSTT:
    def __init__(self, settings: Settings, fallback, client: httpx.Client | None = None):
        self.settings = settings
        self.fallback = fallback
        self._client = client or httpx.Client(timeout=settings.sarvam_timeout_seconds)
        self._keyterms: tuple[str, ...] = ()

    def set_keyterms(self, terms: list[str]) -> None:
        self._keyterms = tuple(terms[:MAX_KEYTERMS])

    def _model_fields(self) -> dict:
        """v2.5 (saarika) and v4 (saaras) take different fields: mode and
        keyterms exist only for saaras, keyterms only for saaras:v4."""
        model = self.settings.sarvam_stt_model
        fields = {}
        if model.startswith("saaras"):
            fields["mode"] = self.settings.sarvam_stt_mode
        if model == "saaras:v4" and self.settings.sarvam_keyterms_enabled and self._keyterms:
            fields["keyterms"] = json.dumps(list(self._keyterms), ensure_ascii=False)
        return fields

    # The rest of the app talks to every STT engine the same way.
    def set_vocabulary(self, names: list[str]) -> None:
        self.fallback.set_vocabulary(names)

    def preload(self) -> None:
        self.fallback.preload()  # keep the backup warm

    @property
    def _vocabulary(self):
        return getattr(self.fallback, "_vocabulary", ())

    def transcribe(
        self,
        audio_bytes: bytes,
        *,
        filename: str | None = None,
        language: str | None = None,
        allow_fallback: bool = True,
    ) -> TranscriptionResult:
        try:
            return self._sarvam(audio_bytes, filename or "audio.wav")
        except NoSpeechError:
            raise
        except Exception as exc:
            logger.warning("voice.stt.sarvam_failed error=%s; using local Whisper", type(exc).__name__)
            return self.fallback.transcribe(
                audio_bytes, filename=filename, language=language, allow_fallback=allow_fallback
            )

    def _sarvam(self, audio_bytes: bytes, filename: str) -> TranscriptionResult:
        result, code = self._request(audio_bytes, filename, self.settings.sarvam_stt_language)
        if code not in {"hi", "en"} and self.settings.sarvam_stt_language == "unknown":
            # Live call: "हाँ" / "ठीक है" came back in Punjabi script ("ਹਾਂ")
            # when Sarvam guessed the language. Callers speak Hindi or
            # English: ask again in Hindi.
            logger.info("voice.stt.sarvam_language_retry detected=%s", code or "-")
            result, _ = self._request(audio_bytes, filename, "hi-IN")
        return result

    def _request(self, audio_bytes: bytes, filename: str, language_code: str):
        content_type = "audio/wav" if filename.lower().endswith(".wav") else "application/octet-stream"
        duration = _duration_seconds(audio_bytes)
        # A 25 s list of medicines takes Sarvam longer than a 2 s "हाँ": a fixed
        # 8 s timeout sent long lists to the weaker local Whisper.
        timeout = max(self.settings.sarvam_timeout_seconds, 4.0 + 0.5 * duration)
        response = self._client.post(
            SARVAM_STT_URL,
            timeout=timeout,
            headers={"api-subscription-key": self.settings.sarvam_api_key},
            files={"file": (filename, audio_bytes, content_type)},
            data={
                "model": self.settings.sarvam_stt_model,
                # "unknown": Sarvam detects Hindi or English itself, so English
                # speech comes back in English letters, Hindi in Devanagari.
                "language_code": language_code,
                **self._model_fields(),
            },
        )
        response.raise_for_status()
        payload = response.json()
        transcript = " ".join(str(payload.get("transcript") or "").split())
        if not any(character.isalnum() for character in transcript):
            raise NoSpeechError(400, "No speech was detected in the audio. Please try again.")
        code = str(payload.get("language_code") or "")[:2].lower()
        logger.info("voice.stt.sarvam_result model=%s audio_s=%.1f words=%s chars=%s language=%s keyterms=%s",
                    self.settings.sarvam_stt_model, duration, len(transcript.split()), len(transcript),
                    code or "-", len(self._keyterms) if "keyterms" in self._model_fields() else 0)
        if self.settings.voice_log_transcripts:
            logger.info("voice.stt.transcript text=%s", redact(transcript))
        return TranscriptionResult(
            transcript=transcript,
            language=code if code in {"hi", "en"} else "hi",
            language_probability=None,
            duration_seconds=None,
        ), code
