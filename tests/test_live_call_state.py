"""Phase 1 conversation state: skip, defer, bounded retries, increments, variants."""
import pytest
from sqlalchemy import func, select

from app.database.models import Order
from tests.test_client_demo import cart, client_catalogue, say, session  # noqa: F401

DOLO, THYRO_12_5, CREM_MIXED, CREM_FRESH = "MED-00025", "MED-00054", "MED-00022", "MED-00024"


def test_skip_during_clarification_drops_only_that_item(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "डोलो 650 के 2 पत्ते, क्रेमाफिन सिरप 2 बोतल, थायरोनॉर्म 12.5 के 5 पत्ते")
    assert cart(r) == [(DOLO, 2, "STRIP"), (THYRO_12_5, 5, "STRIP")]  # one combined acknowledgement
    assert "CREMAFFIN" in r["assistant_text"]
    r = say(client, voice, "छोड़ दो")
    assert "CREMAFFIN नहीं जोड़ी" in r["assistant_text"] and "MIXED FRUIT" not in r["assistant_text"]
    r = say(client, voice, "ऑर्डर कन्फर्म करो")
    text = r["assistant_text"]
    assert "आपके ऑर्डर में" in text and "नहीं जुड़ीं" not in text and "तय नहीं" not in text  # skipped, not unresolved
    assert cart(r) == [(DOLO, 2, "STRIP"), (THYRO_12_5, 5, "STRIP")]


@pytest.mark.parametrize("reply", ["अभी नहीं", "बाद में", "skip", "नहीं चाहिए"])
def test_defer_or_skip_never_asks_the_quantity_again(client, client_catalogue, reply):
    voice = session(client)
    say(client, voice, "डोलो 650")
    r = say(client, voice, reply)
    assert "नहीं जोड़ी" in r["assistant_text"] and "कितनी" not in r["assistant_text"]
    r = say(client, voice, "थायरोनॉर्म 12.5 के 5 पत्ते")
    assert cart(r) == [(THYRO_12_5, 5, "STRIP")]


def test_unclear_replies_stop_after_bounded_retries_and_name_the_item(client, client_catalogue):
    voice = session(client)
    say(client, voice, "डोलो 650 के 2 पत्ते")
    say(client, voice, "क्रेमाफिन सिरप 2 बोतल")
    say(client, voice, "अरे")
    say(client, voice, "हम्म")
    r = say(client, voice, "क्या")
    assert "CREMAFFIN साफ़ समझ नहीं आई" in r["assistant_text"]
    r = say(client, voice, "ऑर्डर कन्फर्म करो")
    assert "CREMAFFIN" in r["assistant_text"].split("आपके ऑर्डर में")[0]  # a genuine request is reported


@pytest.mark.parametrize("turns", [["क्रेमाफिन मिक्स्ड फ्रूट सिरप 2 बोतल"],
                                   ["क्रेमाफिन सिरप 2 बोतल", "मिक्स्ड फ्रूट सिरप"],
                                   ["क्रेमाफिन सिरप 2 बोतल", "दूसरा"]])
def test_variant_named_or_numbered_is_resolved_directly(client, client_catalogue, turns):
    voice = session(client)
    for text in turns:
        r = say(client, voice, text)
    assert cart(r) == [(CREM_MIXED, 2, "BOTTLE")]


def test_counts_increment_replace_and_restate(client, client_catalogue):
    voice = session(client)
    say(client, voice, "डोलो 650 के 4 पत्ते")
    r = say(client, voice, "चार और जोड़ो")
    assert cart(r) == [(DOLO, 8, "STRIP")] and "कुल 8" in r["assistant_text"]
    r = say(client, voice, "डोलो 650 चार और जोड़ो")
    assert cart(r) == [(DOLO, 12, "STRIP")]
    r = say(client, voice, "डोलो 650 बारह की जगह पाँच")
    assert cart(r) == [(DOLO, 5, "STRIP")]
    r = say(client, voice, "डोलो 650 के 3 पत्ते")  # restated: set, not added
    assert cart(r) == [(DOLO, 3, "STRIP")]


def test_safi_with_size_and_bottles_is_added_directly(client, client_catalogue):
    r = say(client, session(client), "साफी 100 एमएल 5 बोतल")
    assert cart(r) == [("MED-00049", 5, "BOTTLE")]


def test_half_strength_in_words_is_thyronorm_12_5(client, client_catalogue):
    r = say(client, session(client), "थायरोनॉर्म साढ़े बारह के 5 पत्ते")
    assert cart(r) == [(THYRO_12_5, 5, "STRIP")]


def test_dr_ortho_forms_stay_apart_in_one_call(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "डॉक्टर ऑर्थो ऑयल 100 एमएल 2 बोतल")  # size and pack clear: added
    assert cart(r) == [("MED-00047", 2, "BOTTLE")]
    r = say(client, voice, "डॉक्टर ऑर्थो ऑयल 60 एमएल 1 बोतल")
    assert ("MED-00048", 1, "BOTTLE") in cart(r) and len(cart(r)) == 2
    r = say(client, voice, "क्रेमाफिन सिरप 2 बोतल")
    assert "MIXED FRUIT" in r["assistant_text"]
    r = say(client, voice, "डॉक्टर ऑर्थो कैप 2 पत्ते")  # a new form during the syrup question
    assert ("MED-00046", 2, "STRIP") in cart(r) and "MIXED FRUIT" in r["assistant_text"]
    r = say(client, voice, "डॉक्टर ऑर्थो बाम 3 पीस")
    assert ("MED-00045", 3, "UNIT") in cart(r) and "MIXED FRUIT" in r["assistant_text"]
    r = say(client, voice, "मिक्स्ड फ्रूट")
    assert (CREM_MIXED, 2, "BOTTLE") in cart(r) and len(cart(r)) == 5
    assert ("MED-00045", 3, "UNIT") in cart(r)  # BALM never became CAP


def test_earlier_calls_in_one_list_and_exact_saved_order(client, client_catalogue, db_session):
    voice = session(client)
    r = say(client, voice, "एम्लोडेक 10 के 5 पत्ते, एटोर्वा 40 के 5 पत्ते, एपी ड्रॉप आई ड्रॉप 2 बोतल")
    # "एपी ड्रॉप आई ड्रॉप 2 बोतल" names APDROP EYE DROP exactly (MED-00064):
    # added with its own count; DM is never offered.
    assert cart(r) == [("MED-00030", 5, "STRIP"), ("MED-00041", 5, "STRIP"), ("MED-00064", 2, "BOTTLE")]
    assert "APDROP EYE DROPS" in r["assistant_text"] and "APDROP DM" not in r["assistant_text"]
    assert len(cart(r)) == 3
    r = say(client, voice, "ऑर्डर कन्फर्म करो")
    assert "आपके ऑर्डर में" in r["assistant_text"]
    r = say(client, voice, "कन्फर्म कर दूँ?")
    assert r["assistant_text"] == "क्या ऑर्डर कन्फर्म कर दूँ? हाँ या नहीं बोलें।"
    assert db_session.scalar(select(func.count()).select_from(Order)) == 0
    say(client, voice, "हाँ")
    say(client, voice, "हाँ")
    assert db_session.scalar(select(func.count()).select_from(Order)) == 1
