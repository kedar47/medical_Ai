"""Simulated transport tests. None of these are live PSTN calls.

The media tests speak Plivo on the wire through `PlivoSocket`, which shows the
test the handler's internal packet shape (media / mark / clear).
"""
import base64
import binascii
import io
import threading
import time
import wave
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from starlette.websockets import WebSocketDisconnect

from app.api.telephony_routes import get_call_session_factory
from app.core.config import get_settings
from app.core.exceptions import NoSpeechError, VoiceError
from app.database.models import CallLog, Order, OrderSession, VoiceSession
from app.main import app
from app.schemas.voice import VoiceSessionCreate, VoiceTurnRequest
from app.services.telephony.audio_bridge import (
    PLAYBACK_FRAME_BYTES,
    UtteranceBuffer,
    cache_greeting_pcm,
    cache_reply,
    clear_greeting_cache,
    clear_reply_cache,
    decode,
    frames,
    get_greeting_pcm,
    pcm_frames,
    wav,
)
from app.services.telephony.call_manager import CallManager, _is_fast_confirmation
from app.services.telephony import plivo_adapter
from app.services.telephony.mulaw import pcm_to_ulaw, ulaw_to_pcm
from app.services.telephony.plivo_client import PlivoClient, outbound_config_issues
from app.services.voice.types import SynthesizedAudio, TranscriptionResult
from app.services.voice_service import VoiceService, initial_greeting_text

TOKEN = "stream-secret"
MEDIA_PATH = "/telephony/plivo/media/" + TOKEN
ADMIN = {"Authorization": "Bearer monitor-secret"}


def _to_plivo(packet):
    event = packet.get("event")
    if event == "start":
        meta = packet["start"]
        out = {"event": "start", "sequenceNumber": 0, "start": {
            "callId": meta.get("call_sid"), "streamId": meta.get("stream_sid"),
            "accountId": meta.get("account_sid"), "tracks": ["inbound"],
            "mediaFormat": {"encoding": meta.get("media_format", {}).get("encoding"),
                            "sampleRate": meta.get("media_format", {}).get("sample_rate")}}}
        phone = meta.get("from")
        out["extra_headers"] = f"callerPhone={phone.lstrip('+') if phone else 'none'}"
        return out
    if event == "media":
        out = {"event": "media", "sequenceNumber": packet.get("sequence_number"),
               "streamId": packet.get("stream_sid")}
        if "media" in packet:
            payload = packet["media"].get("payload")
            try:
                payload = base64.b64encode(pcm_to_ulaw(base64.b64decode(payload, validate=True))).decode()
            except (ValueError, binascii.Error):
                pass  # Invalid audio goes on the wire unchanged.
            out["media"] = {"track": "inbound", "payload": payload}
        return out
    if event == "mark":
        return {"event": "playedStream", "streamId": packet.get("stream_sid"), "name": packet["mark"]["name"]}
    if event == "clear":
        return {"event": "clearedAudio", "streamId": packet.get("stream_sid")}
    if event == "stop":
        return {"event": "stop", "streamId": packet.get("stream_sid"), "stop": packet.get("stop", {})}
    return packet


class PlivoSocket:
    def __init__(self, ws):
        self.ws = ws
        self.stream = None

    def send_json(self, packet):
        if packet.get("event") == "start":
            self.stream = packet["start"].get("stream_sid")
        self.ws.send_json(_to_plivo(packet))

    def receive_json(self):
        packet = self.ws.receive_json()
        event = packet.get("event")
        if event == "playAudio":
            pcm = ulaw_to_pcm(base64.b64decode(packet["media"]["payload"]))
            return {"event": "media", "stream_sid": self.stream, "media": {"payload": base64.b64encode(pcm).decode()}}
        if event == "checkpoint":
            return {"event": "mark", "stream_sid": packet["streamId"], "mark": {"name": packet["name"]}}
        if event == "clearAudio":
            return {"event": "clear", "stream_sid": packet["streamId"]}
        return packet


@contextmanager
def media_socket(client, query=""):
    with client.websocket_connect(MEDIA_PATH + query) as ws:
        yield PlivoSocket(ws)


@pytest.fixture(autouse=True)
def telephony_settings(monkeypatch):
    s = get_settings()
    for key, value in {"telephony_enabled": True, "telephony_provider": "plivo", "telephony_end_silence_ms": 700,
                       "plivo_stream_token": TOKEN, "plivo_auth_id": "", "plivo_auth_token": "",
                       "plivo_caller_id": "", "telephony_public_base_url": "https://demo.example.com",
                       "telephony_monitor_token": "monitor-secret", "telephony_max_call_seconds": 30,
                       "greeting_delay_ms": 0}.items():
        monkeypatch.setattr(s, key, value)
    plivo_adapter._callers.clear()


class STT:
    def __init__(self, text="add two strips of clomin"):
        self.text = text

    def transcribe(self, audio_bytes, **kwargs):
        with wave.open(io.BytesIO(audio_bytes)) as reader:
            assert reader.getframerate() == 8000
            assert reader.getnchannels() == 1
        return TranscriptionResult(transcript=self.text, language="en")


class TTS:
    def synthesize(self, text, **kwargs):
        return SynthesizedAudio(data=wav(bytes(1600)), sample_rate=8000, voice="mock")


def start(reference="test-call", stream="stream-1", phone="+919876543210"):
    return {"event": "start", "stream_sid": stream, "start": {
        "call_sid": reference, "stream_sid": stream, "from": phone,
        "account_sid": "account", "media_format": {"encoding": "audio/x-mulaw", "sample_rate": 8000}}}


def send_audio(ws, sequence=1):
    voiced = (np.ones(1600, dtype="<i2") * 2000).tobytes()
    ws.send_json({"event": "media", "stream_sid": "stream-1", "sequence_number": sequence,
                  "media": {"payload": base64.b64encode(voiced + bytes(8 * 1600)).decode()}})


def send_voiced(ws, sequence, frames=1):
    voiced = (np.ones(1600, dtype="<i2") * 2000).tobytes() * frames
    ws.send_json({"event": "media", "stream_sid": "stream-1", "sequence_number": sequence,
                  "media": {"payload": base64.b64encode(voiced).decode()}})


def drain(ws):
    count = 0
    while True:
        packet = ws.receive_json()
        if packet["event"] == "media":
            assert len(decode(packet["media"]["payload"])) == PLAYBACK_FRAME_BYTES
            count += 1
        if packet["event"] == "mark":
            ws.send_json(packet)
            return packet, count


@pytest.fixture
def plivo_outbound_settings(monkeypatch):
    s = get_settings()
    values = {
        "telephony_provider": "plivo",
        "telephony_enabled": True,
        "plivo_auth_id": "MAAUTHID",
        "plivo_auth_token": "auth-token",
        "plivo_api_base_url": "https://api.plivo.com",
        "plivo_caller_id": "+912269874610",
        "plivo_stream_token": TOKEN,
        "telephony_public_base_url": "https://demo.example.com",
        "telephony_allowed_destinations": "",
    }
    for key, value in values.items():
        monkeypatch.setattr(s, key, value)
    return s


@pytest.fixture
def dashboard_auth(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "dashboard_enabled", True)
    monkeypatch.setattr(s, "dashboard_token", "dashboard-secret")
    return {"Authorization": "Bearer dashboard-secret"}


REQUEST_UUID = "9834029e-58b6-11e1-8a3e-123456789abc"
CALL_UUID = "c1a2b3c4-0000-4000-8000-123456789abc"


class FakeResponse:
    status_code = 201

    def json(self):
        return {"api_id": "api", "message": "call fired", "request_uuid": REQUEST_UUID}


class FakeHTTP:
    def __init__(self):
        self.requests = []

    def post(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return FakeResponse()


class FakeProvider:
    def __init__(self):
        self.requests = []

    def connect(self, **kwargs):
        self.requests.append(kwargs)
        return {"provider_call_reference": REQUEST_UUID, "provider_status": "call fired"}


@pytest.fixture
def simulated_gateway(client, session_factory, monkeypatch):
    original = VoiceService.__init__
    stt = STT()
    settings = get_settings()
    clear_greeting_cache()
    for language in ("hi", "en"):
        voice = settings.voice_tts_voice_hi if language == "hi" else settings.voice_tts_voice_en
        cache_greeting_pcm(initial_greeting_text(language), voice, wav(bytes(1600)), settings.voice_tts_speed)
    def init(self, db, **kwargs):
        original(self, db, stt=stt, tts=TTS())
    monkeypatch.setattr(VoiceService, "__init__", init)
    app.dependency_overrides[get_call_session_factory] = lambda: session_factory
    yield client, stt
    clear_greeting_cache()


def test_disabled_and_invalid_auth(client):
    assert client.get("/telephony/status").json()["live_verified"] is False
    assert client.get("/telephony/calls/x").status_code == 401
    assert client.post("/telephony/mock/incoming", json={"call_reference": "x"}).status_code == 401
    assert client.post("/telephony/mock/incoming", headers=ADMIN, json={"call_reference": "x"}).status_code == 404
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/telephony/plivo/media/wrong") as ws:
            ws.receive_json()
    # The old /telephony/media socket and status callback are gone.
    assert client.post("/telephony/status-callback?token=x", json={}).status_code == 404
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/telephony/media") as ws:
            ws.receive_json()
    get_settings().telephony_enabled = False
    assert client.post("/telephony/mock/incoming", headers=ADMIN, json={"call_reference": "x"}).status_code == 503
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(MEDIA_PATH) as ws:
            ws.receive_json()
    assert client.get("/voice/status").status_code == 200


def test_incoming_mapping_retry_and_private_monitor(client, db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "telephony_provider", "mock")
    payload = {"call_reference": "retry", "customer_phone": "restricted"}
    first = client.post("/telephony/mock/incoming", headers=ADMIN, json=payload).json()
    second = client.post("/telephony/mock/incoming", headers=ADMIN, json=payload).json()
    assert first == second
    call = db_session.scalar(select(CallLog))
    voice = db_session.scalar(select(VoiceSession))
    order = db_session.scalar(select(OrderSession))
    assert call.voice_session_id == voice.voice_session_id
    assert call.order_session_id == order.session_id
    assert call.customer_phone is None
    result = client.get(f"/telephony/calls/{call.call_id}", headers=ADMIN).json()
    assert "customer_phone" not in result
    assert "stream-secret" not in str(result)
    listed = client.get("/telephony/calls", headers=ADMIN)
    assert listed.status_code == 200 and len(listed.json()) == 1
    assert "customer_phone" not in listed.text
    assert client.get("/telephony/calls").status_code == 401
    assert client.get("/telephony/calls/nope", headers=ADMIN).status_code == 404


@pytest.mark.parametrize("payload", ["!", "", base64.b64encode(b"a").decode(), "A" * 140001], ids=["bad-base64", "empty", "odd-length", "oversize"])
def test_invalid_audio(payload):
    with pytest.raises(ValueError):
        decode(payload)


@pytest.mark.parametrize("rate", [8000, 16000, 24000, 48000])
def test_encode_resample_and_roundtrip(rate):
    output = io.BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes((10000 * np.sin(2 * np.pi * 440 * np.arange(rate) / rate)).astype("<i2").tobytes())
    encoded = frames(output.getvalue())
    assert len(encoded) == 5
    assert all(len(decode(frame)) == PLAYBACK_FRAME_BYTES for frame in encoded)


def test_greeting_pcm_cache_resamples_and_frames():
    clear_greeting_cache()
    try:
        output = io.BytesIO()
        with wave.open(output, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(24000)
            writer.writeframes((10000 * np.sin(2 * np.pi * 440 * np.arange(24000) / 24000)).astype("<i2").tobytes())
        size = cache_greeting_pcm("cached greeting", "voice-a", output.getvalue())
        pcm = get_greeting_pcm("cached greeting", "voice-a")
        assert pcm is not None and len(pcm) == size
        assert len(pcm) % PLAYBACK_FRAME_BYTES == 0
        assert get_greeting_pcm("other greeting", "voice-a") is None
        chunks = pcm_frames(pcm)
        assert chunks
        assert all(len(decode(chunk)) >= PLAYBACK_FRAME_BYTES and len(decode(chunk)) % 320 == 0
                   for chunk in chunks)
    finally:
        clear_greeting_cache()


def test_speak_uses_cached_reply():
    settings = get_settings()
    voice = settings.voice_tts_voice_hi
    clear_reply_cache()
    try:
        cache_reply("confirm", voice, settings.voice_tts_speed, b"cached", 8000, "cached-voice")
        manager = type("Manager", (), {"voice": None})()
        audio = CallManager.speak(manager, "confirm", "hi")
        assert audio.data == b"cached"
        assert audio.sample_rate == 8000
        assert audio.voice == "cached-voice"
    finally:
        clear_reply_cache()


@pytest.mark.parametrize("text", [
    "हाँ",
    "haan",
    "confirm",
    "ORDERS CONFIRMED CURTURE",
    "yes, confirm kar do",
])
def test_fast_confirmation_matches(text):
    assert _is_fast_confirmation(text)


@pytest.mark.parametrize("text", [
    "नहीं",
    "no change the quantity",
    "remove CRAMAFIN",
    "CREMAFFIN 10",
    "",
])
def test_fast_confirmation_rejects(text):
    assert not _is_fast_confirmation(text)


def test_audio_buffer_bounded():
    buf = UtteranceBuffer()
    for _ in range(1000):
        assert buf.feed(bytes(1600))[0] == []
    assert len(buf.audio) == 0
    voiced = (np.ones(800, dtype="<i2") * 1000).tobytes()
    turns = []
    for _ in range(130):
        result, _ = buf.feed(voiced)
        turns.extend(result)
    assert len(turns) == 1 and len(turns[0]) == 192000
    assert len(buf.audio) < 192000


def test_complete_simulated_phone_order(simulated_gateway, seed_catalogue, db_session):
    client, stt = simulated_gateway
    with media_socket(client) as ws:
        ws.send_json({"event": "connected"})
        ws.send_json(start())
        assert drain(ws)[1] > 0
        requests = ["add two strips of clomin", "add one strip of brufen", "200 mg",
                    "change clomin tab quantity to three strips", "show summary", "yes confirm"]
        for sequence, text in enumerate(requests, 1):
            stt.text = text
            send_audio(ws, sequence)
            packet, _ = drain(ws)
        assert packet["mark"]["name"].startswith("done-")
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    db_session.expire_all()
    call = db_session.scalar(select(CallLog))
    order = db_session.scalar(select(Order))
    assert call.status == "COMPLETED" and call.ended_at
    assert call.confirmed_order_id == order.order_id
    assert order.call_reference_id == "test-call"
    assert order.confirmation_source == "TELEPHONY_PLIVO"
    assert len(order.line_items) == 2
    assert next(line for line in order.line_items if line.medicine_id == "MED-00003").quantity == 3
    assert db_session.scalar(select(func.count()).select_from(Order)) == 1


@pytest.mark.parametrize("text", ["change unknown quantity to three strips", "change clomin tab quantity to 101 strips", "change clomin tab quantity to zero strips"])
def test_failed_corrections_never_change_the_order(simulated_gateway, seed_catalogue, db_session, text):
    client, stt = simulated_gateway
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        for seq, request in enumerate(["add one strip of clomin", "show summary", text, "show summary", "yes confirm"], 1):
            stt.text = request
            send_audio(ws, seq)
            drain(ws)
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    # The failed correction is read back as "nothing changed" and no longer
    # blocks the caller's explicit confirmation of the unchanged order.
    order = db_session.scalar(select(Order))
    assert [(line.medicine_id, line.quantity) for line in order.line_items] == [("MED-00003", 1)]


def test_noise_without_speech_is_skipped_and_call_continues(simulated_gateway, seed_catalogue, db_session):
    # Live call 2026-11-18: a 0.8 s noise burst held no speech, STT raised
    # "No speech was detected" and the whole call ended as a voice failure.
    client, stt = simulated_gateway
    stt.text = "add two strips of clomin"
    calls = {"count": 0}
    original = stt.transcribe

    def noisy_first(audio_bytes, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise NoSpeechError(400, "No speech was detected in the audio. Please try again.")
        return original(audio_bytes, **kwargs)

    stt.transcribe = noisy_first
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        send_audio(ws, 1)
        time.sleep(0.5)
        send_audio(ws, 2)
        drain(ws)
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert calls["count"] == 2
    call = db_session.scalar(select(CallLog))
    assert call.error_category is None and call.status != "FAILED"
    assert db_session.scalar(select(OrderSession)).items


def test_call_speech_recognition_stays_in_starting_language(simulated_gateway, seed_catalogue, db_session):
    # Live call 2026-11-18: one English-looking turn switched the session to
    # English, and English-mode Whisper then turned Hindi speech into nonsense.
    client, stt = simulated_gateway
    stt.text = "add two strips of clomin"
    languages = []
    original = stt.transcribe

    def recording(audio_bytes, **kwargs):
        languages.append(kwargs.get("language"))
        assert kwargs.get("allow_fallback") is False  # no English retry on calls
        return original(audio_bytes, **kwargs)

    stt.transcribe = recording
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        send_audio(ws, 1)
        drain(ws)
        send_audio(ws, 2)
        drain(ws)
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert db_session.scalar(select(VoiceSession)).language == "en"
    assert languages == ["hi", "hi"]


def test_unknown_medicine_not_added(simulated_gateway, seed_catalogue, db_session):
    client, stt = simulated_gateway
    stt.text = "add two strips of nonexistentxyz"
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        send_audio(ws)
        drain(ws)
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert not db_session.scalar(select(OrderSession)).items


@pytest.mark.parametrize("packet", [{"event": "media", "stream_sid": "stream-1", "sequence_number": 1, "media": {"payload": "!"}},
                                    {"event": "media", "stream_sid": "other", "sequence_number": 2,
                                     "media": {"payload": base64.b64encode(bytes(320)).decode()}}])
def test_invalid_packet_cleanup(simulated_gateway, packet, db_session):
    client, _ = simulated_gateway
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        ws.send_json(packet)
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    call = db_session.scalar(select(CallLog))
    assert call.status == "FAILED" and call.error_category == "PROTOCOL"


def test_disconnect_and_reconnect_rejected(simulated_gateway, db_session, caplog):
    client, _ = simulated_gateway
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
    with media_socket(client) as ws:
        ws.send_json(start())
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    messages = [record.message for record in caplog.records]
    assert any("telephony.media.websocket_disconnect" in message for message in messages)
    assert any("close_source=websocket_disconnect" in message for message in messages)
    assert db_session.scalar(select(func.count()).select_from(CallLog)) == 1
    assert db_session.scalar(select(func.count()).select_from(VoiceSession)) == 1
    assert db_session.scalar(select(CallLog)).status == "DISCONNECTED"


@pytest.mark.parametrize("component", ["transcribe_audio", "greeting"])
def test_voice_failures_cleanup(simulated_gateway, db_session, monkeypatch, component):
    client, _ = simulated_gateway
    def fail(*args, **kwargs):
        raise VoiceError(503, "simulated component failure")
    monkeypatch.setattr(CallManager if component == "greeting" else VoiceService, component, fail)
    with media_socket(client) as ws:
        ws.send_json(start())
        if component == "transcribe_audio":
            drain(ws)
            send_audio(ws)
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    call = db_session.scalar(select(CallLog))
    assert call.status == "FAILED" and call.error_category == "VOICE"


def test_queue_full_drops_turn_without_closing_call(simulated_gateway, db_session, monkeypatch, caplog):
    client, _ = simulated_gateway
    entered = threading.Event()
    release = threading.Event()
    original_process = CallManager.process

    def blocked_process(self, call_id, pcm, cancelled, *args):
        entered.set()
        assert release.wait(10)
        return original_process(self, call_id, pcm, cancelled, *args)

    monkeypatch.setattr(CallManager, "process", blocked_process)
    # Turn 1 is in flight; turns 2-3 fill the queue (size 2); turn 4 is dropped.
    monkeypatch.setattr(get_settings(), "telephony_turn_queue_size", 2)
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        send_audio(ws, 1)
        assert entered.wait(10)
        for sequence in (2, 3, 4):
            send_audio(ws, sequence)
        release.set()
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            while True:
                ws.receive_json()
    assert any("telephony.media.turn_dropped" in record.message for record in caplog.records)
    call = db_session.scalar(select(CallLog))
    assert call.status != "FAILED" and call.error_category != "PROTOCOL"


def test_timeout_cleanup(simulated_gateway, db_session, monkeypatch):
    client, _ = simulated_gateway
    monkeypatch.setattr(get_settings(), "telephony_silence_seconds", 0)
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert db_session.scalar(select(CallLog)).error_category == "TIMEOUT"


def test_browser_correction_integration_and_new_session(client, seed_catalogue):
    session = client.post("/voice/sessions", json={"language": "en"}).json()
    path = f"/voice/sessions/{session['voice_session_id']}/turns"
    def turn(text):
        result = client.post(path, json={"text": text, "speak": False})
        assert result.status_code == 200, result.text
        return result.json()
    turn("add one strip of clomin")
    turn("show summary")
    result = turn("clomin tab ki quantity three strips kar do")
    assert result["intent"] == "update_item"
    assert result["order_summary"]["items"][0]["quantity"] == 3
    assert turn("yes confirm")["order"] is None  # Fresh summary first.
    result = turn("yes confirm")
    assert result["order"]
    audio_path = f"/voice/sessions/{session['voice_session_id']}/audio-turns"
    assert client.post(audio_path, files={"file": ("a.wav", wav(bytes(1600)), "audio/wav")}).status_code == 409
    fresh = client.post("/voice/sessions", json={"language": "en"}).json()
    assert fresh["voice_session_id"] != session["voice_session_id"]
    assert "Start new order" in client.get("/voice-demo").text


def test_postgres_concurrent_incoming(session_factory):
    with session_factory() as db:
        if db.bind.dialect.name != "postgresql":
            pytest.skip("PostgreSQL advisory locking required")
    def create():
        with session_factory() as db:
            return CallManager(db).incoming("plivo", "concurrent").call_id
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(lambda _: create(), range(2)))
    assert result[0] == result[1]
    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(CallLog)) == 1
        assert db.scalar(select(func.count()).select_from(VoiceSession)) == 1


@pytest.mark.parametrize("text", ["add one strip of clomin", "एक स्ट्रिप क्लोमिन जोड़ो", "ek strip clomin add karo"])
def test_multilingual_mock_audio_turns(simulated_gateway, seed_catalogue, db_session, text):
    client, stt = simulated_gateway
    stt.text = text
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        send_audio(ws)
        drain(ws)
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    items = db_session.scalar(select(OrderSession)).items
    assert len(items) == 1 and items[0].quantity == 1


def test_long_summary_is_not_truncated():
    from app.services.telephony.speech import synthesize_full
    class RecordingTTS(TTS):
        def __init__(self):
            self.texts = []
        def synthesize(self, text, **kwargs):
            self.texts.append(text)
            return super().synthesize(text, **kwargs)
    tts = RecordingTTS()
    text = " ".join(f"Medicine number {i}, quantity two strips." for i in range(30))
    audio = synthesize_full(tts, text, "en", 100)
    assert " ".join(tts.texts) == text
    assert len(tts.texts) > 1
    assert frames(audio.data)


def test_disconnect_after_saved_order_preserves_order(db_session, seed_catalogue):
    stt = STT()
    voice = VoiceService(db_session, stt=stt, tts=TTS())
    service = CallManager(db_session, voice)
    call = service.incoming("mock", "after-save")
    service.claim(call.call_id, "stream")
    for text in ["add one strip of clomin", "show summary", "yes confirm"]:
        stt.text = text
        turn = service.process(call.call_id, bytes(1600), threading.Event())
    assert turn.order
    service.finish(call.call_id, "network_disconnect")
    service.finish(call.call_id, "provider_retry")
    assert db_session.scalar(select(func.count()).select_from(Order)) == 1
    assert service.get(call.call_id).status == "COMPLETED"


def test_disconnect_during_stt_cannot_confirm(db_session, seed_catalogue):
    cancelled = threading.Event()
    class HangupSTT(STT):
        def transcribe(self, audio_bytes, **kwargs):
            cancelled.set()
            return TranscriptionResult(transcript="yes confirm", language="en")
    voice = VoiceService(db_session, stt=HangupSTT(), tts=TTS())
    service = CallManager(db_session, voice)
    call = service.incoming("mock", "during-stt")
    service.claim(call.call_id, "stream")
    for text in ["add one strip of clomin", "show summary"]:
        voice.process_text(call.voice_session_id, VoiceTurnRequest(text=text, speak=False))
    assert service.process(call.call_id, bytes(1600), cancelled) is None
    service.finish(call.call_id, "network_disconnect")
    assert db_session.scalar(select(func.count()).select_from(Order)) == 0


def test_interrupted_summary_requires_new_readback(db_session, seed_catalogue):
    service = CallManager(db_session, VoiceService(db_session, tts=TTS()))
    call = service.incoming("mock", "interrupted")
    voice = service.voice
    for text in ["add one strip of clomin", "show summary"]:
        voice.process_text(call.voice_session_id, VoiceTurnRequest(text=text, speak=False))
    service.invalidate_summary(call.call_id)
    result = voice.process_text(call.voice_session_id, VoiceTurnRequest(text="yes confirm", speak=False))
    assert result.order is None and result.order_summary


def test_cached_greeting_plays_without_tts(simulated_gateway, monkeypatch, caplog):
    client, _ = simulated_gateway

    def fail_tts(*args, **kwargs):
        raise AssertionError("greeting must use the startup cache")

    monkeypatch.setattr(TTS, "synthesize", fail_tts)
    with media_socket(client) as ws:
        ws.send_json(start())
        mark, count = drain(ws)
        assert count > 0 and mark["stream_sid"] == "stream-1"
        ws.send_json({"event": "stop", "stream_sid": "stream-1", "stop": {
            "call_sid": "test-call", "account_sid": "account", "reason": "callended", "error": "bad-media"}})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    messages = [record.message for record in caplog.records]
    assert not any("telephony.tts.done" in message for message in messages)
    assert any("telephony.playback.start kind=greeting" in message for message in messages)
    outgoing = next(message for message in messages if "telephony.media.outgoing_first" in message)
    assert '"event":"playAudio"' in outgoing
    assert '"contentType":"audio/x-mulaw"' in outgoing
    assert "<base64:" in outgoing
    fmt = next(message for message in messages if "telephony.media.format_check" in message)
    assert "event=playAudio" in fmt
    assert "raw_pcm=True" in fmt
    assert "pcm_multiple_320=True" in fmt
    assert "keys=['event', 'media']" in fmt
    assert "media_keys=['contentType', 'payload', 'sampleRate']" in fmt
    frame = next(message for message in messages if "telephony.playback.frame_sent" in message)
    assert "sent_at_ms=" in frame
    assert any("telephony.media.raw_incoming event=start" in message for message in messages)
    stop = next(message for message in messages if "telephony.media.stop_event" in message)
    assert "callended" in stop and "bad-media" in stop
    assert any("close_source=stop_event" in message for message in messages)
    assert any("telephony.media.close_sent code=1000" in message for message in messages)


def test_greeting_delay_experiment(simulated_gateway, monkeypatch, caplog):
    client, _ = simulated_gateway
    monkeypatch.setattr(get_settings(), "greeting_delay_ms", 200)
    with media_socket(client) as ws:
        started = time.monotonic()
        ws.send_json(start())
        drain(ws)
        assert time.monotonic() - started >= 0.15
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert any("telephony.playback.greeting_delay_start delay_ms=200" in record.message
               for record in caplog.records)


def test_no_cancel_during_greeting(simulated_gateway, caplog):
    client, _ = simulated_gateway
    with media_socket(client) as ws:
        ws.send_json(start())
        send_voiced(ws, 1, frames=5)
        events = []
        while True:
            packet = ws.receive_json()
            events.append(packet["event"])
            if packet["event"] == "mark":
                ws.send_json(packet)
                break
        assert "clear" not in events
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert any("telephony.media.audio_discarded reason=greeting" in record.message
               for record in caplog.records)
    assert not any("telephony.playback.cancel reason=barge_in" in record.message
                   for record in caplog.records)


def test_reply_barge_in_requires_sustained_speech(simulated_gateway, monkeypatch, caplog):
    client, stt = simulated_gateway

    def long_tts(self, text, **kwargs):
        return SynthesizedAudio(data=wav(bytes(32000)), sample_rate=8000, voice="mock")

    monkeypatch.setattr(TTS, "synthesize", long_tts)
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        stt.text = "add one strip of clomin"
        send_audio(ws, 1)
        assert ws.receive_json()["event"] == "media"
        send_voiced(ws, 2, frames=1)
        assert ws.receive_json()["event"] != "clear"
        for sequence in range(3, 7):
            send_voiced(ws, sequence, frames=1)
        while True:
            packet = ws.receive_json()
            if packet["event"] == "clear":
                break
            assert packet["event"] == "media"
        assert packet["stream_sid"] == "stream-1"
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert any("telephony.playback.cancel reason=barge_in" in record.message
               and "caller_turn_bytes=" in record.message for record in caplog.records)


def test_provider_clear_keeps_call_open(simulated_gateway, monkeypatch, caplog):
    client, stt = simulated_gateway

    def long_tts(self, text, **kwargs):
        return SynthesizedAudio(data=wav(bytes(32000)), sample_rate=8000, voice="mock")

    monkeypatch.setattr(TTS, "synthesize", long_tts)
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        stt.text = "add one strip of clomin"
        send_audio(ws, 1)
        assert ws.receive_json()["event"] == "media"
        for sequence in range(2, 7):
            send_voiced(ws, sequence, frames=1)
        while ws.receive_json()["event"] != "clear":
            pass
        ws.send_json({"event": "clear", "stream_sid": "stream-1"})
        send_audio(ws, 7)
        assert ws.receive_json()["event"] in {"media", "mark"}
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert any("telephony.media.clear_ignored reason=provider_clear" in record.message
               for record in caplog.records)
    assert not any("telephony.media.close_sent" in record.message
                   and "stop_reason=provider_clear" in record.message
                   for record in caplog.records)


def test_database_failure_recorded(simulated_gateway, monkeypatch, db_session):
    from sqlalchemy.exc import OperationalError
    client, _ = simulated_gateway
    def fail(*args):
        raise OperationalError("simulated", {}, Exception("unavailable"))
    monkeypatch.setattr(CallManager, "process", fail)
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        send_audio(ws)
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert db_session.scalar(select(CallLog)).error_category == "DATABASE"


def test_plivo_client_builds_real_dial_request(plivo_outbound_settings):
    http = FakeHTTP()
    result = PlivoClient(plivo_outbound_settings, http).connect(
        customer_phone="+919876543210", call_id="call_test"
    )
    assert result["provider_call_reference"] == REQUEST_UUID
    assert outbound_config_issues(plivo_outbound_settings) == []
    url, request = http.requests[0]
    assert url == "https://api.plivo.com/v1/Account/MAAUTHID/Call/"
    assert request["auth"] == ("MAAUTHID", "auth-token")
    body = request["json"]
    assert body["from"] == "912269874610"
    assert body["to"] == "919876543210"
    assert body["answer_url"] == f"https://demo.example.com/telephony/plivo/answer/{TOKEN}?bot_call_id=call_test"
    assert body["answer_method"] == "POST"
    assert body["hangup_url"] == f"https://demo.example.com/telephony/plivo/hangup/{TOKEN}"
    assert body["time_limit"] == get_settings().telephony_max_call_seconds


def test_plivo_client_rejects_incomplete_configuration(plivo_outbound_settings, monkeypatch):
    monkeypatch.setattr(plivo_outbound_settings, "plivo_auth_token", "")
    http = FakeHTTP()
    with pytest.raises(VoiceError) as exc:
        PlivoClient(plivo_outbound_settings, http).connect(
            customer_phone="+919876543210", call_id="call_test"
        )
    assert "PLIVO_AUTH_TOKEN" in exc.value.extra["missing"]
    assert not http.requests


def test_start_outbound_creates_provider_backed_call(db_session, plivo_outbound_settings):
    service = CallManager(db_session, VoiceService(db_session, stt=STT(), tts=TTS()))
    provider = FakeProvider()
    result = service.start_outbound("+919876543210", "en", client=provider)
    call = db_session.scalar(select(CallLog).where(CallLog.call_id == result["call_id"]))
    session = db_session.scalar(
        select(VoiceSession).where(VoiceSession.voice_session_id == call.voice_session_id)
    )
    assert call.status == "RINGING"
    assert call.provider == "plivo"
    assert call.provider_call_reference == REQUEST_UUID
    assert call.customer_phone == "+919876543210"
    assert session.language == "en"
    assert provider.requests[0]["call_id"] == result["call_id"]


def test_answered_outbound_call_reuses_the_call_record(simulated_gateway, db_session, plivo_outbound_settings):
    client, _ = simulated_gateway
    service = CallManager(db_session, VoiceService(db_session, stt=STT(), tts=TTS()))
    outbound = service.start_outbound("+919876543210", "hi", client=FakeProvider())
    answer = f"/telephony/plivo/answer/{TOKEN}?bot_call_id={outbound['call_id']}"
    form = {"CallUUID": CALL_UUID, "RequestUUID": REQUEST_UUID, "Direction": "outbound",
            "From": "912269874610", "To": "919876543210"}
    # A hint that does not match the dial request is refused.
    assert client.post(answer, data={**form, "RequestUUID": "other-request"}).status_code == 409
    response = client.post(answer, data=form)
    assert response.status_code == 200
    assert f"/telephony/plivo/media/{TOKEN}?bot_call_id={outbound['call_id']}" in response.text
    assert "callerPhone=919876543210" in response.text  # the customer, not our number
    packet = start(reference=CALL_UUID)
    packet["start"]["account_sid"] = "10236548"  # Plivo's numeric account number
    with media_socket(client, f"?bot_call_id={outbound['call_id']}") as ws:
        ws.send_json(packet)
        drain(ws)
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    db_session.expire_all()
    call = db_session.scalar(select(CallLog).where(CallLog.call_id == outbound["call_id"]))
    assert call.provider_call_reference == CALL_UUID
    assert call.stream_sid == "stream-1"
    assert db_session.scalar(select(func.count()).select_from(CallLog)) == 1


@pytest.mark.parametrize("status,reason", [("busy", "provider_busy"), ("no-answer", "provider_no-answer"),
                                           ("timeout", "provider_timeout")])
def test_hangup_callback_ends_unanswered_call(client, db_session, plivo_outbound_settings, status, reason):
    service = CallManager(db_session, VoiceService(db_session, stt=STT(), tts=TTS()))
    call = service.start_outbound("+919876543210", "hi", client=FakeProvider())
    payload = {"CallUUID": CALL_UUID, "RequestUUID": REQUEST_UUID, "CallStatus": status}
    assert client.post("/telephony/plivo/hangup/wrong", data=payload).status_code == 401
    response = client.post(f"/telephony/plivo/hangup/{TOKEN}", data=payload)
    assert response.status_code == 200 and response.json() == {"received": True}
    db_session.expire_all()
    saved = db_session.scalar(select(CallLog).where(CallLog.call_id == call["call_id"]))
    assert saved.status == "FAILED"
    assert saved.error_category == "PROVIDER"
    assert saved.disconnect_reason == reason


def test_dashboard_outbound_uses_operator_auth_and_validates_phone(
    client, dashboard_auth, plivo_outbound_settings, monkeypatch
):
    seen = []
    def fake_start(self, customer_phone, language):
        seen.append((customer_phone, language))
        return {"call_id": "call_out"}
    monkeypatch.setattr(CallManager, "start_outbound", fake_start)
    assert client.post("/dashboard/calls/outbound", json={"customer_phone": "123"}).status_code == 401
    bad = client.post(
        "/dashboard/calls/outbound",
        headers=dashboard_auth,
        json={"customer_phone": "123"},
    )
    assert bad.status_code == 422
    good = client.post(
        "/dashboard/calls/outbound",
        headers=dashboard_auth,
        json={"customer_phone": "+919876543210", "language": "hi"},
    )
    assert good.status_code == 200 and good.json()["call_id"] == "call_out"
    assert seen == [("+919876543210", "hi")]


def test_call_detail_includes_conversation_transcripts(
    simulated_gateway, seed_catalogue, db_session, dashboard_auth
):
    client, stt = simulated_gateway
    stt.text = "add one strip of clomin"
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        send_audio(ws)
        drain(ws)
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    call = db_session.scalar(select(CallLog))
    response = client.get(f"/dashboard/calls/{call.call_id}", headers=dashboard_auth)
    assert response.status_code == 200
    transcripts = response.json()["transcripts"]
    assert [turn["speaker"] for turn in transcripts] == ["CALLER", "AGENT"]
    assert "clomin" in transcripts[0]["text"].lower()
    assert transcripts[0]["text"] == stt.text


def test_speech_parts_split_sentences_and_numbered_options():
    from app.services.telephony.speech import speech_parts
    text = ("Please say the correct full name, strength, or medicine ID: 1) BRUFEN 200MG 15'S "
            "2) BRUFEN 400MG 15'S 3) BRUFEN 600MG 15'S")
    parts = speech_parts(text)
    assert parts[0] == "Please say the correct full name, strength, or medicine ID:"
    assert " ".join(parts) == " ".join(text.split())
    assert len(parts) >= 3
    hindi = speech_parts("ठीक है, BRUFEN (200MG 15'S) की 4 स्ट्रिप जोड़ दी। ऑर्डर में अभी 1 आइटम हैं।")
    assert hindi == ["ठीक है, BRUFEN (200MG 15'S) की 4 स्ट्रिप जोड़ दी।", "ऑर्डर में अभी 1 आइटम हैं।"]
    assert speech_parts("2.5 ml") == ["2.5 ml"]


def test_reply_starts_playing_before_the_whole_reply_is_synthesized(
    simulated_gateway, seed_catalogue, monkeypatch, caplog
):
    # Live calls waited 4-8 s of synthesis before any reply audio. Now the
    # first sentence plays while the rest is still being synthesized.
    client, stt = simulated_gateway
    stt.text = "add two strips of clomin"  # three-sentence reply
    spoken = []
    original = TTS.synthesize

    def slow(self, text, **kwargs):
        time.sleep(0.2)
        spoken.append(text)
        return original(self, text, **kwargs)

    monkeypatch.setattr(TTS, "synthesize", slow)
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        send_audio(ws, 1)
        drain(ws)
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert len(spoken) >= 3
    messages = [record.message for record in caplog.records]
    started = next(i for i, m in enumerate(messages) if "telephony.playback.start kind=reply" in m)
    finished = next(i for i, m in enumerate(messages) if "telephony.tts.done" in m)
    assert started < finished


def test_kokoro_reuses_audio_for_repeated_text(monkeypatch):
    import numpy as np
    from app.services.voice.tts import KokoroTextToSpeech
    calls = []

    class Engine:
        def create(self, text, **kwargs):
            calls.append(text)
            return np.array([0.0, 0.1], dtype=np.float32), 24000

    adapter = KokoroTextToSpeech(get_settings())
    monkeypatch.setattr(adapter, "_get_engine", lambda: Engine())
    first = adapter.synthesize("Please say the quantity.", language="en")
    second = adapter.synthesize("Please   say the quantity.", language="en")
    adapter.synthesize("Please say the quantity.", language="hi")
    assert first is second
    assert len(calls) == 2



def test_long_speech_heard_as_nothing_asks_to_repeat(db_session, seed_catalogue):
    # The client's call 2026-11-21: ~11 s of speech, STT found nothing, and the
    # caller heard silence. Six seconds or more now gets "please repeat".
    from app.core.exceptions import NoSpeechError

    class DeafSTT(STT):
        def transcribe(self, audio_bytes, **kwargs):
            raise NoSpeechError(400, "No speech was detected in the audio. Please try again.")

    voice = VoiceService(db_session, stt=DeafSTT(), tts=TTS())
    service = CallManager(db_session, voice)
    call = service.incoming("mock", "deaf")
    service.claim(call.call_id, "stream")
    reply = service.process(call.call_id, bytes(7 * 16000), threading.Event(), False)
    assert reply is not None and "साफ़ सुनाई नहीं दिया" in reply.assistant_text
    assert reply.status.value == "ACTIVE"
    assert service.process(call.call_id, bytes(16000), threading.Event(), False) is None


def test_natural_pause_does_not_end_the_turn():
    import numpy as np
    from app.services.telephony.audio_bridge import UtteranceBuffer, FRAME_BYTES
    loud = (np.ones(FRAME_BYTES // 2) * 3000).astype("<i2").tobytes()
    buf = UtteranceBuffer(end_silence_ms=1600)
    turns = []
    for chunk in [loud] * 5 + [bytes(FRAME_BYTES)] * 10 + [loud] * 5 + [bytes(FRAME_BYTES)] * 16:
        turns += buf.feed(chunk)[0]
    assert len(turns) == 1 and len(turns[0]) == (5 + 10 + 5 + 16) * FRAME_BYTES


def test_back_to_back_turns_are_merged_once():
    import asyncio
    from app.api.telephony_routes import merge_queued_turns
    q = asyncio.Queue()
    for item in [(1, b"b"), (1, b"c"), (2, b"d")]:
        q.put_nowait(item)
    assert merge_queued_turns(q, 1, b"a", 100) == (b"abc", 2)
    assert q.qsize() == 1


def test_speech_onset_keeps_preroll():
    # A soft first sound before the threshold is kept (200 ms pre-roll).
    from app.services.telephony.audio_bridge import FRAME_BYTES
    soft = (np.ones(FRAME_BYTES // 2) * 200).astype("<i2").tobytes()
    loud = (np.ones(FRAME_BYTES // 2) * 3000).astype("<i2").tobytes()
    buf = UtteranceBuffer(end_silence_ms=300)
    turns = []
    for chunk in [bytes(FRAME_BYTES)] * 5 + [soft] * 2 + [loud] * 3 + [bytes(FRAME_BYTES)] * 3:
        turns += buf.feed(chunk)[0]
    assert len(turns) == 1
    assert turns[0].startswith(soft * 2)


def test_long_dictation_is_cut_at_a_pause_not_mid_word():
    from app.services.telephony.audio_bridge import FRAME_BYTES
    loud = (np.ones(FRAME_BYTES // 2) * 3000).astype("<i2").tobytes()
    quiet = (np.ones(FRAME_BYTES // 2) * 600).astype("<i2").tobytes()  # still voiced: a short breath
    buf = UtteranceBuffer(max_seconds=2, end_silence_ms=1600)
    # 20 frames = max. A dip 4 frames before the limit is where the cut goes.
    sequence = [loud] * 15 + [quiet] + [loud] * 10
    turns = []
    for chunk in sequence:
        turns += buf.feed(chunk)[0]
    assert len(turns) == 1 and len(turns[0]) == 16 * FRAME_BYTES
    assert turns[0].endswith(quiet)
    assert bytes(buf.audio) == loud * 10  # the rest starts the next turn, nothing lost


def test_repeated_media_packet_is_skipped_not_fatal(simulated_gateway, seed_catalogue, db_session, caplog):
    client, stt = simulated_gateway
    stt.text = "add one strip of clomin"
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        send_audio(ws, 5)
        send_voiced(ws, 5)  # the same sequence again
        drain(ws)
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    call = db_session.scalar(select(CallLog))
    assert call.error_category is None
    assert any("telephony.media.stale_packet" in r.message for r in caplog.records)
    assert any("telephony.media.audio_stats" in r.message and "stale=1" in r.message for r in caplog.records)


def test_ack_is_not_played_over_a_caller_still_dictating(simulated_gateway, seed_catalogue, monkeypatch, caplog):
    # Order collecting: the caller paused and went on with the list while the
    # first batch was being processed. "... जोड़ दी। आगे बताइए।" is only an ack:
    # it is dropped, the newer turn is answered, and both items are kept.
    client, stt = simulated_gateway
    calls, transcribing = [], threading.Event()
    original = stt.transcribe

    def slow(audio_bytes, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            transcribing.set()
            time.sleep(0.6)
        return original(audio_bytes, **kwargs)

    monkeypatch.setattr(stt, "transcribe", slow)
    stt.text = "add one strip of clomin"
    with media_socket(client) as ws:
        ws.send_json(start())
        drain(ws)
        send_audio(ws, 1)
        assert transcribing.wait(5)
        send_audio(ws, 2)  # spoken while the first turn is still processing
        while ws.receive_json()["event"] != "media":
            pass
        ws.send_json({"event": "stop", "stream_sid": "stream-1"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert any("telephony.reply.skipped reason=caller_still_dictating" in r.message for r in caplog.records)
    assert len(calls) == 2


def test_collect_ack_detection():
    from app.api.telephony_routes import is_collect_ack
    assert is_collect_ack("ठीक है, BRUFEN 400MG की 3 स्ट्रिप जोड़ दी। ऑर्डर में अभी 1 आइटम हैं। आगे बताइए।")
    assert not is_collect_ack("BRUFEN 200MG चाहिए, 400MG या 600MG?")
    assert not is_collect_ack("कृपया दवा और मात्रा ध्यान से सुनें। आपके ऑर्डर में: 1) X. सही हो तो कन्फर्म कहें।")
