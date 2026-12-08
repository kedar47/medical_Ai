"""Whole-list splitting with Sarvam's chat model. Never calls Sarvam."""
import json

import httpx

from app.core.config import get_settings
from app.services.voice.order_extractor import SarvamOrderExtractor, pieces_from
from tests.test_client_demo import client_catalogue, session, say, cart  # noqa: F401

LIST = "मुझे डोलो 650 के चार पत्ते, ब्रूफेन 200 के पाँच पत्ते और कैलपोल सिरप 250 एक बोतल चाहिए।"
PIECES = ["डोलो 650 के चार पत्ते", "ब्रूफेन 200 के पाँच पत्ते", "कैलपोल सिरप 250 एक बोतल"]


def fake_client(pieces=None, *, fail=False, raw=None):
    def handler(request):
        if fail:
            return httpx.Response(500)
        items = [{"heard": p} for p in pieces or []]
        content = raw if raw is not None else "```json\n" + json.dumps({"items": items}, ensure_ascii=False) + "\n```"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_pieces_are_the_callers_own_words():
    assert pieces_from([{"heard": p} for p in PIECES], LIST) == PIECES


def test_a_reworded_piece_throws_the_answer_away():
    # Live check 2026-12-08: Sarvam turned the unknown "सरफाइजेशन" into a
    # catalogue name. It may only cut the sentence, never choose a medicine.
    text = "ब्रूफेन 200 के तीन पत्ते, सरफाइजेशन तीन"
    assert pieces_from([{"heard": "ब्रूफेन 200 के तीन पत्ते"}, {"heard": "CETIRIZINE 3"}], text) is None


def test_sarvam_failure_or_bad_json_leaves_the_turn_to_the_rules():
    settings = get_settings()
    assert SarvamOrderExtractor(settings, fake_client(fail=True)).extract(LIST) is None
    assert SarvamOrderExtractor(settings, fake_client(raw="sorry")).extract(LIST) is None


def _use_sarvam(monkeypatch, pieces):
    settings = get_settings()
    monkeypatch.setattr(settings, "voice_order_extractor", "sarvam")
    monkeypatch.setattr(settings, "sarvam_api_key", "test")
    monkeypatch.setattr("app.services.voice_service.build_order_extractor",
                        lambda s: SarvamOrderExtractor(s, fake_client(pieces)))


def test_extracted_list_is_added_at_once(client, client_catalogue, monkeypatch):
    _use_sarvam(monkeypatch, PIECES)
    voice = session(client)
    say(client, voice, "मेरा नाम टेस्ट है।")
    reply = say(client, voice, LIST)
    assert sorted(cart(reply)) == sorted([("MED-00025", 4, "STRIP"), ("MED-00013", 5, "STRIP"),
                                          ("MED-103167", 1, "BOTTLE")]), reply["assistant_text"]


def test_unknown_piece_is_named_not_guessed(client, client_catalogue, monkeypatch):
    text = "ब्रूफेन 200 के तीन पत्ते, सरफाइजेशन तीन"
    _use_sarvam(monkeypatch, ["ब्रूफेन 200 के तीन पत्ते", "सरफाइजेशन तीन"])
    voice = session(client)
    say(client, voice, "मेरा नाम टेस्ट है।")
    reply = say(client, voice, text)
    assert cart(reply) == [("MED-00013", 3, "STRIP")]
    assert "सरफाइजेशन हमारी लिस्ट में नहीं मिली" in reply["assistant_text"]
