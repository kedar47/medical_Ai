"""Live call 2026-12-09 (third): DR ORTHO / SAFI / THYRONORM 12.5 / CREMAFINE vs CREMAFFIN."""
import pytest
from sqlalchemy import func, select

from app.database.models import Order
from tests.test_client_demo import cart, client_catalogue, say, session  # noqa: F401

BALM, CAP, OIL_60 = "MED-00045", "MED-00046", "MED-00048"


# Formulation safety: the spoken form is never swapped for one that fits the pack.

@pytest.mark.parametrize("text", ["डॉक्टर ऑर्थो बाम 5 पत्ते", "Dr Ortho balm 5 पत्ते", "dr ortho बाम 5 पत्ते"])
def test_balm_in_strips_keeps_the_balm_and_asks_the_pack(client, client_catalogue, text):
    voice = session(client)
    r = say(client, voice, text)
    assert "DR ORTHO BALM" in r["assistant_text"] and "CAP" not in r["assistant_text"]
    assert cart(r) == []
    r = say(client, voice, "5 पीस")
    assert cart(r) == [(BALM, 5, "UNIT")]


def test_capsule_in_strips_is_still_the_capsule(client, client_catalogue):
    r = say(client, session(client), "डॉक्टर ऑर्थो कैप्सूल 5 पत्ते")
    assert cart(r) == [(CAP, 5, "STRIP")]


def test_add_then_confirm_in_one_sentence_reads_back_and_saves_once(client, client_catalogue, db_session):
    voice = session(client)
    say(client, voice, "डोलो 650 के 2 पत्ते")
    r = say(client, voice, "डॉक्टर ऑर्थो ऑयल 60 एमएल 5 ऐड करो, ऑर्डर कन्फर्म करो")
    assert "DR ORTHO OIL 60ML की 5 बोतल" in r["assistant_text"] and "BALM" not in r["assistant_text"]
    assert db_session.scalar(select(func.count()).select_from(Order)) == 0
    r = say(client, voice, "हाँ")
    assert (OIL_60, 5, "BOTTLE") in cart(r)
    assert "आपके ऑर्डर में" in r["assistant_text"] and "DR ORTHO OIL 60ML - 5 बोतल" in r["assistant_text"]
    assert db_session.scalar(select(func.count()).select_from(Order)) == 0  # the change is reviewed first
    say(client, voice, "हाँ")
    say(client, voice, "हाँ")
    assert db_session.scalar(select(func.count()).select_from(Order)) == 1


# Catalogue matching.

@pytest.mark.parametrize("text,size", [("साफी 100 एमएल 5 बोतल", "100ML"), ("साफी 200 एमएल 2 बोतल", "200ML")])
def test_safi_is_recognised_with_its_own_size(client, client_catalogue, text, size):
    r = say(client, session(client), text)
    assert f"SAFI {size}" in r["assistant_text"] and "500ML" not in r["assistant_text"]


def test_thyronorm_12_5_is_one_strength(client, client_catalogue):
    r = say(client, session(client), "थायरोनॉर्म 12.5 के 5 पत्ते")
    assert cart(r) == [("MED-00054", 5, "STRIP")] and "THYRONORM 12.5MG" in r["assistant_text"]
    r = say(client, session(client), "थायरोनॉर्म 5 के 5 पत्ते")  # no THYRONORM 5: never 12.5
    assert cart(r) == []


# Similar names and the pending queue.

def test_cremafine_tablet_is_not_a_cremaffin_syrup(client, client_catalogue):
    r = say(client, session(client), "क्रेमाफाइन फ्रेश टैबलेट 5 पत्ते")
    assert "CREMAFINE FRESH TAB" in r["assistant_text"] and "SYRUP" not in r["assistant_text"]


def test_new_tablet_during_syrup_question_keeps_both(client, client_catalogue):
    voice = session(client)
    say(client, voice, "क्रेमाफिन सिरप 2 बोतल")
    r = say(client, voice, "क्रेमाफाइन फ्रेश टैबलेट 5 पत्ते")
    assert "CREMAFINE FRESH TAB की 5 स्ट्रिप" in r["assistant_text"]
    r = say(client, voice, "मिक्स्ड फ्रूट")  # answers the syrup question, with its own count
    assert cart(r) == [("MED-00022", 2, "BOTTLE")]
    assert "CREMAFINE FRESH TAB की 5 स्ट्रिप" in r["assistant_text"]
    r = say(client, voice, "हाँ")
    assert ("MED-00024", 5, "STRIP") in cart(r) and len(cart(r)) == 2


def test_filler_words_are_not_reported_as_medicines_not_added(client):
    from app.services.voice_service import VoiceService
    service = VoiceService.__new__(VoiceService)
    assert service._only_filler("ऑर्डर कन्फर्म")
    assert service._only_filler("हाँ जी")
    assert not service._only_filler("CREMAFINE")
