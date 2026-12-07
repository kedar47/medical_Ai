"""Sarvam speech-to-text adapter: success, no speech, and Whisper backup."""
import httpx
import pytest

from app.core.config import Settings
from app.core.exceptions import NoSpeechError
from app.services.voice.sarvam_stt import SARVAM_STT_URL, SarvamSTT
from app.services.voice.types import TranscriptionResult


class FakeWhisper:
    def __init__(self):
        self.calls = 0
        self.vocabulary = None

    def transcribe(self, audio_bytes, *, filename=None, language=None, allow_fallback=True):
        self.calls += 1
        return TranscriptionResult(transcript="whisper text", language=language or "hi")

    def set_vocabulary(self, names):
        self.vocabulary = list(names)

    def preload(self):
        pass


def settings():
    return Settings(DATABASE_URL="sqlite://", sarvam_api_key="test-key", voice_stt_provider="sarvam",
                    sarvam_stt_model="saarika:v2.5")


def adapter(handler):
    whisper = FakeWhisper()
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return SarvamSTT(settings(), whisper, client=client), whisper


def test_sarvam_transcript_is_used_and_key_sent_in_header():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("api-subscription-key")
        seen["body"] = request.content
        return httpx.Response(200, json={"transcript": " दो स्ट्रिप  ब्रूफेन 400 ", "language_code": "hi-IN"})

    stt, whisper = adapter(handler)
    result = stt.transcribe(b"RIFFdata", filename="turn.wav", language="hi")
    assert result.transcript == "दो स्ट्रिप ब्रूफेन 400"
    assert result.language == "hi"
    assert seen["url"] == SARVAM_STT_URL
    assert seen["key"] == "test-key"
    assert b"saarika:v2.5" in seen["body"]
    assert whisper.calls == 0


def test_english_answer_is_marked_english():
    stt, _ = adapter(lambda r: httpx.Response(200, json={"transcript": "Dolo 650", "language_code": "en-IN"}))
    assert stt.transcribe(b"x", filename="a.wav").language == "en"


@pytest.mark.parametrize("transcript", ["", "  ", "।", "..."])
def test_empty_transcript_is_no_speech_not_a_whisper_retry(transcript):
    stt, whisper = adapter(lambda r: httpx.Response(200, json={"transcript": transcript}))
    with pytest.raises(NoSpeechError):
        stt.transcribe(b"x", filename="a.wav")
    assert whisper.calls == 0


@pytest.mark.parametrize("response", [
    httpx.Response(401, json={"error": "bad key"}),
    httpx.Response(429, json={"error": "quota"}),
    httpx.Response(500, text="oops"),
    httpx.Response(200, text="not json"),
])
def test_any_sarvam_failure_falls_back_to_whisper(response):
    stt, whisper = adapter(lambda r: response)
    assert stt.transcribe(b"x", filename="a.wav", language="hi").transcript == "whisper text"
    assert whisper.calls == 1


def test_network_error_falls_back_to_whisper():
    def handler(request):
        raise httpx.ConnectTimeout("slow", request=request)

    stt, whisper = adapter(handler)
    assert stt.transcribe(b"x", filename="a.wav").transcript == "whisper text"
    assert whisper.calls == 1


def test_vocabulary_goes_to_backup_engine():
    stt, whisper = adapter(lambda r: httpx.Response(200, json={"transcript": "x"}))
    stt.set_vocabulary(["BRUFEN", "DOLO 650"])
    assert whisper.vocabulary == ["BRUFEN", "DOLO 650"]


def test_build_stt_uses_sarvam_only_with_a_key():
    from app.services.voice import build_stt, reset_shared_engines

    reset_shared_engines()
    try:
        assert isinstance(build_stt(settings()), SarvamSTT)
        reset_shared_engines()
        no_key = Settings(DATABASE_URL="sqlite://", voice_stt_provider="sarvam", sarvam_api_key="")
        assert not isinstance(build_stt(no_key), SarvamSTT)
    finally:
        reset_shared_engines()


def test_other_language_guess_is_retried_as_hindi():
    calls = []

    def handler(request):
        body = request.content
        calls.append(b"hi-IN" in body)
        if b"hi-IN" in body:
            return httpx.Response(200, json={"transcript": "हाँ", "language_code": "hi-IN"})
        return httpx.Response(200, json={"transcript": "ਹਾਂ", "language_code": "pa-IN"})

    stt, _ = adapter(handler)
    assert stt.transcribe(b"x", filename="a.wav").transcript == "हाँ"
    assert calls == [False, True]


# ---- saaras:v4 (2026-12-07): mode, keyterms, v2.5 unchanged ---------------
def _fields(model, **extra):
    seen = {}

    def handler(request):
        seen["body"] = request.content.decode("utf-8", "replace")
        return httpx.Response(200, json={"transcript": "डोलो 650 के 2 पत्ते", "language_code": "hi-IN",
                                         "request_id": "r1", "language_probability": 0.9})

    stt = SarvamSTT(Settings(DATABASE_URL="sqlite://", sarvam_api_key="k", voice_stt_provider="sarvam",
                             sarvam_stt_model=model, **extra), FakeWhisper(),
                    client=httpx.Client(transport=httpx.MockTransport(handler)))
    stt.set_keyterms(["DOLO-650", "BRUFEN", "DUPHALAC SYP 150ML"])
    result = stt.transcribe(b"RIFFdata", filename="turn.wav")
    return seen["body"], result


def _field(body, name):
    import re
    match = re.search(rf'name="{name}"\r\n\r\n(.*?)\r\n--', body, re.S)
    return match.group(1) if match else None


def test_saaras_v4_sends_mode_and_no_keyterms_by_default():
    body, result = _fields("saaras:v4")
    assert _field(body, "model") == "saaras:v4"
    assert _field(body, "mode") == "transcribe"
    assert _field(body, "keyterms") is None  # off by default: wrong-name substitutions
    assert result.transcript == "डोलो 650 के 2 पत्ते" and result.language == "hi"


def test_saaras_v4_keyterms_are_one_json_list_when_enabled():
    import json
    body, _ = _fields("saaras:v4", sarvam_keyterms_enabled=True, sarvam_stt_mode="codemix")
    assert _field(body, "mode") == "codemix"
    assert json.loads(_field(body, "keyterms")) == ["DOLO-650", "BRUFEN", "DUPHALAC SYP 150ML"]


def test_saarika_gets_neither_mode_nor_keyterms():
    body, _ = _fields("saarika:v2.5", sarvam_keyterms_enabled=True)
    assert _field(body, "model") == "saarika:v2.5"
    assert _field(body, "mode") is None and _field(body, "keyterms") is None


def test_catalogue_keyterms_respect_sarvam_limits():
    from app.services.voice.sarvam_stt import MAX_KEYTERM_CHARS, MAX_KEYTERMS, catalogue_keyterms
    rows = [(f"MEDICINE NUMBER {i}", f"{i}MG TAB 10'S") for i in range(40)]
    rows += [("DUPHALAC", "SYP 150ML"), ("DUPHALAC", "SYP 250ML"), ("X" * 90, "")]
    terms = catalogue_keyterms(rows)
    assert len(terms) <= MAX_KEYTERMS and all(len(t) <= MAX_KEYTERM_CHARS for t in terms)
    assert len(set(terms)) == len(terms)
    assert "DUPHALAC" in terms and not any("10'S" in t for t in terms)  # pack counts are never biased


def test_catalogue_keyterms_name_variants_after_names():
    from app.services.voice.sarvam_stt import catalogue_keyterms
    terms = catalogue_keyterms([("DUPHALAC", "SYP 150ML"), ("DUPHALAC", "SYP 250ML"), ("DOLO-650", "TAB 15'S")])
    assert terms == ["DUPHALAC", "DOLO-650", "DUPHALAC SYP 150ML", "DUPHALAC SYP 250ML"]
