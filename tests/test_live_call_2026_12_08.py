"""The client's test call of 2026-12-08, one problem per test.

Texts are as Sarvam wrote them on the call.
"""
from app.database.models import Order
from tests.test_client_demo import client_catalogue, session, say, cart  # noqa: F401

ALLEGRA_M, BECOSULES = "MED-107122", "MED-106842"
ANAFORTAN_SYP, ANAFORTAN_TAB = "MED-00009", "MED-00010"
ARACHITOL_INJ = "MED-00011"
BRUFEN200, CEROM, CETIRIZINE = "MED-00013", "MED-00016", "MED-00029"
CALPOL_120, CALPOL_250 = "MED-103166", "MED-103167"


def start(client):
    voice = session(client)
    say(client, voice, "मेरा नाम टेस्ट है।")
    return voice


def test_misheard_names_from_the_call_are_found(client, client_catalogue):
    voice = start(client)
    reply = say(client, voice, "मुझे एलेग्र्रा एम 5 पत्ते चाहिए, एनाफोर्टन सिरप 30 एम एल 4 बोतल, "
                               "एनाफोर्टन टैब 5 पत्ते, आर्सीटॉल इंजेक्शन 4 डिब्बे।")
    assert cart(reply) == [(ALLEGRA_M, 5, "STRIP"), (ANAFORTAN_SYP, 4, "BOTTLE"),
                           (ANAFORTAN_TAB, 5, "STRIP"), (ARACHITOL_INJ, 4, "BOX")]
    assert "नहीं मिली" not in reply["assistant_text"]


def test_open_question_is_asked_again_when_caller_names_the_next_medicine(client, client_catalogue):
    voice = start(client)
    asked = say(client, voice, "केलपॉल के 4 पत्ते")
    assert "CALPOL" in asked["assistant_text"]
    moved_on = say(client, voice, "बीकासूल सिरप 100 एम एल, 5 बॉटल।")
    # BECOSULES is added; CALPOL is asked again, not dropped and not added.
    text = moved_on["assistant_text"]
    assert "BECOSULES SYRUP 100ML की 5 बोतल जोड़ दी" in text
    assert text.endswith("CALPOL PAED DROPS 15ML चाहिए, SUSPENSION 120MG 60ML या SUSPENSION 250MG 60ML?")
    assert "छोड़ दिया" not in text
    picked = say(client, voice, "तीसरा")
    assert cart(picked) == [(BECOSULES, 5, "BOTTLE"), (CALPOL_250, 4, "BOTTLE")]


def test_filler_words_are_not_a_medicine(client, client_catalogue):
    voice = start(client)
    reply = say(client, voice, "अभी और ऐड करना है, ब्रोफेन 200 के 5 पत्ते जोड़ दो।")
    assert cart(reply) == [(BRUFEN200, 5, "STRIP")]
    assert "अभी करना" not in reply["assistant_text"]
    assert "नहीं मिली" not in reply["assistant_text"]


def test_name_and_count_answer_a_quantity_question(client, client_catalogue):
    voice = start(client)
    asked = say(client, voice, "ब्रोफेन 200 के।")
    assert "BRUFEN 200MG" in asked["assistant_text"]
    reply = say(client, voice, "अभी और ऐड करना है, ब्रोफेन 200 के 5 पत्ते जोड़ दो।")
    assert cart(reply) == [(BRUFEN200, 5, "STRIP")]


def test_yes_and_a_name_asks_about_that_medicine(client, client_catalogue):
    voice = start(client)
    say(client, voice, "ब्रोफेन 200 के 5 पत्ते")
    reply = say(client, voice, "हाँ और चाहिए सेरम।")
    assert "CEROM 500" in reply["assistant_text"]


def test_a_volume_is_never_a_count(client, client_catalogue):
    voice = start(client)
    asked = say(client, voice, "सेरोम 500")
    assert "CEROM 500" in asked["assistant_text"]
    reply = say(client, voice, "सस्पेंशन 60 एम एल।")
    assert all(item[0] != CEROM for item in cart(reply))


def test_form_and_size_narrow_the_choice_and_first_one_picks(client, client_catalogue):
    voice = start(client)
    asked = say(client, voice, "केलपॉल के 4 पत्ते")
    assert "PAED DROPS" in asked["assistant_text"]
    narrowed = say(client, voice, "सस्पेंशन 60 एम एल।")
    assert cart(narrowed) == []
    assert "PAED" not in narrowed["assistant_text"]
    assert "120MG" in narrowed["assistant_text"] and "250MG" in narrowed["assistant_text"]
    picked = say(client, voice, "पहले वाले का 4 जोड़ दीजिए।")
    assert cart(picked) == [(CALPOL_120, 4, "BOTTLE")]
    assert "नहीं मिली" not in picked["assistant_text"]


def test_first_one_with_a_count_picks_from_the_question(client, client_catalogue):
    voice = start(client)
    say(client, voice, "केलपॉल")
    picked = say(client, voice, "दूसरे वाले की 4 बोतल जोड़ दीजिए।")
    assert cart(picked) == [(CALPOL_120, 4, "BOTTLE")]


def test_yes_confirm_in_any_form_after_the_read_back_places_the_order(client, client_catalogue, db_session):
    voice = start(client)
    say(client, voice, "सिट्रिजन के 10 पत्ते")
    readback = say(client, voice, "ऑर्डर कन्फर्म कर दूँ?")
    assert "CETIRIZINE TAB - 10 स्ट्रिप" in readback["assistant_text"]
    assert readback["status"] == "ACTIVE"
    done = say(client, voice, "हाँ, कन्फर्म करूँ।")
    assert done["status"] == "CONFIRMED"
    assert db_session.query(Order).count() == 1
    again = say(client, voice, "हाँ कन्फर्म कर दूँगा।")
    assert "पहले ही कन्फर्म" in again["assistant_text"]
    assert db_session.query(Order).count() == 1


def test_a_question_to_confirm_without_yes_still_needs_a_yes(client, client_catalogue):
    voice = start(client)
    say(client, voice, "सिट्रिजन के 10 पत्ते")
    say(client, voice, "ऑर्डर कन्फर्म कर दूँ?")
    again = say(client, voice, "कन्फर्म कर दूँ?")
    assert again["status"] == "ACTIVE"
    assert "हाँ" in again["assistant_text"]
    done = say(client, voice, "हाँ")
    assert done["status"] == "CONFIRMED"
