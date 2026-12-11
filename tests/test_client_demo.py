"""Whole phone conversations against the client's demo list (data/client_demo_medicines.csv).

Texts are written the way Sarvam speech-to-text returns them: Hindi speech in
Devanagari, English speech in English letters.
"""
import re
from pathlib import Path

import pytest

from app.database.models import Order
from app.services.import_service import import_medicines_from_csv

CSV = Path(__file__).resolve().parents[1] / "data" / "client_demo_medicines.csv"


@pytest.fixture
def client_catalogue(db_session):
    import_medicines_from_csv(db_session, CSV)


def session(client, language="hi"):
    return client.post("/voice/sessions", json={"language": language}).json()


def say(client, voice, text):
    response = client.post(
        f"/voice/sessions/{voice['voice_session_id']}/turns",
        json={"text": text, "speak": False},
    )
    assert response.status_code == 200, response.text
    return response.json()


def cart(result):
    summary = result.get("order_summary") or {}
    return [(i["medicine_id"], i["quantity"], i["unit"]) for i in summary.get("items", [])]


def test_catalogue_is_the_clients_list_only():
    import csv

    rows = list(csv.DictReader(CSV.open(encoding="utf-8")))
    names = {r["medicine_name"] for r in rows}
    assert len(names) == 28  # 20 picked + 6 from his sample calls + 2 from his test calls
    assert "CROCIN" not in names and "CETIRIZINE" not in names


# ---- the full call: name, medicine, read-back, confirm, saved ---------------

def test_full_call_with_name_is_saved_with_the_order(client, client_catalogue, db_session):
    voice = session(client)
    assert "अपना नाम" in voice["message"]
    thanked = say(client, voice, "मेरा नाम महेश्वरी है")
    assert thanked["assistant_text"].startswith("धन्यवाद महेश्वरी जी।")
    asked = say(client, voice, "ऑगमेंटिन")
    assert asked["assistant_text"] == "AUGMENTIN 375MG चाहिए, 625, DDS 30ML या DUO 30ML?"
    say(client, voice, "625")
    added = say(client, voice, "दो पत्ते")
    assert cart(added) == [("MED-103153", 2, "STRIP")]
    readback = say(client, voice, "नहीं")
    assert "AUGMENTIN 625 - 2 स्ट्रिप" in readback["assistant_text"]
    assert "कन्फर्म" in readback["assistant_text"]
    done = say(client, voice, "हाँ")
    assert done["status"] == "CONFIRMED"
    order = db_session.query(Order).one()
    assert order.customer_name == "महेश्वरी"


@pytest.mark.parametrize("answer,name", [
    ("महेश्वरी", "महेश्वरी"),
    ("जी, रमेश बोल रहा हूँ", "रमेश"),
    ("my name is ravi kumar", "Ravi Kumar"),
    ("मुझे मेरा नाम नितिन प्रजापति है।", "नितिन प्रजापति"),
])
def test_name_answers(client, client_catalogue, answer, name):
    reply = say(client, session(client), answer)["assistant_text"]
    assert reply.startswith(f"धन्यवाद {name} जी।") or reply.startswith(f"Thank you, {name}.")


def test_name_is_optional_when_caller_orders_at_once(client, client_catalogue):
    voice = session(client)
    assert say(client, voice, "डोलो 650 दो पत्ते")["order_summary"]["items"][0]["medicine_id"] == "MED-104706"


def test_hello_asks_name_once_then_moves_on(client, client_catalogue):
    voice = session(client)
    assert "नाम" in say(client, voice, "हेलो")["assistant_text"]
    assert "कौन सी दवा" in say(client, voice, "हाँ जी")["assistant_text"]
    assert cart(say(client, voice, "सेरिडॉन एक पत्ता")) == [("MED-106998", 1, "STRIP")]


# ---- each demo medicine, said the Hindi way ----------------------------------

@pytest.mark.parametrize("heard,medicine_id", [
    ("पैंटोसिड दो पत्ते", "MED-105058"),
    ("डाइजीन दो पत्ते", "MED-100031"),
    ("एलेग्रा एम दो पत्ते", "MED-107122"),
    ("डिस्प्रिन दो पत्ते", "MED-107061"),
    ("सेरिडॉन दो पत्ते", "MED-106998"),
    ("नेबिस्टार दो पत्ते", "MED-105666"),
    ("डोलो 650 दो पत्ते", "MED-104706"),
    ("सेरोम 500 दो पत्ते", "MED-00016"),
    ("क्लोमिन दो पत्ते", "MED-00003"),
    ("ब्रूफेन 400 दो पत्ते", "MED-00014"),
    ("वैलेंटास 50 दो पत्ते", "MED-105837"),
    ("मोंटेयर 10 दो पत्ते", "MED-101597"),
])
def test_single_line_orders(client, client_catalogue, heard, medicine_id):
    assert cart(say(client, session(client), heard)) == [(medicine_id, 2, "STRIP")]


@pytest.mark.parametrize("heard,question", [
    ("वैलेंटास", "VALENTAS 100MG चाहिए, 25MG या 50MG?"),
    ("लिम्सी", "LIMCEE TAB चाहिए या ZINC TAB?"),
    ("ब्रूफेन", "BRUFEN 200MG चाहिए, 400MG या 600MG?"),
])
def test_variant_questions_read_naturally(client, client_catalogue, heard, question):
    assert say(client, session(client), heard)["assistant_text"] == question


def test_syrup_counted_in_bottles_even_when_caller_says_patte(client, client_catalogue):
    result = say(client, session(client), "बिकोसूल्स दो पत्ते")
    assert cart(result) == [("MED-106842", 2, "BOTTLE")]
    assert "2 बोतल" in result["assistant_text"]


def test_two_medicines_in_one_sentence(client, client_catalogue):
    result = say(client, session(client), "कॉम्बिफ्लेम दो पत्ते और डिस्प्रिन एक पत्ता")
    assert cart(result) == [("MED-107150", 2, "BOTTLE"), ("MED-107061", 1, "STRIP")]
    assert result["assistant_text"].count("जोड़ दी") == 2


def test_second_of_two_medicines_waits_for_its_variant(client, client_catalogue):
    voice = session(client)
    first = say(client, voice, "डोलो 650 दो पत्ते और वैलेंटास")
    assert "DOLO 650MG की 2 स्ट्रिप जोड़ दी" in first["assistant_text"]  # added at once
    assert "VALENTAS 100MG चाहिए" in first["assistant_text"]
    say(client, voice, "25")
    assert ("MED-105836", 3, "STRIP") in cart(say(client, voice, "तीन"))


def test_unlisted_strength_offers_the_listed_pack(client, client_catalogue):
    voice = session(client)
    offered = say(client, voice, "पैंटोसिड 40")
    assert "PANTOCID" in offered["assistant_text"] and "हाँ या नहीं" in offered["assistant_text"]
    assert cart(say(client, voice, "दो")) == [("MED-105058", 2, "STRIP")]


def test_medicine_outside_the_list_is_not_found(client, client_catalogue):
    result = say(client, session(client), "क्रोसिन दो पत्ते")
    assert result["order_summary"] is None or not cart(result)
    assert "लिस्ट में नहीं" in result["assistant_text"]


def test_no_to_read_back_asks_what_to_change_and_confirm_still_works(client, client_catalogue):
    voice = session(client)
    say(client, voice, "डिस्प्रिन दो पत्ते")
    say(client, voice, "बस इतना ही")
    assert "क्या बदलना है" in say(client, voice, "नहीं")["assistant_text"]
    say(client, voice, "डिस्प्रिन तीन पत्ते कर दो")
    readback = say(client, voice, "बस")
    assert "कन्फर्म" in readback["assistant_text"]
    assert say(client, voice, "कन्फर्म")["status"] == "CONFIRMED"


def test_english_call(client, client_catalogue):
    voice = session(client, "en")
    say(client, voice, "My name is Ravi")
    added = say(client, voice, "Dolo 650 two strips")
    assert cart(added) == [("MED-104706", 2, "STRIP")]
    assert "confirm" in say(client, voice, "no that's all")["assistant_text"].lower()
    assert say(client, voice, "yes")["status"] == "CONFIRMED"


# ---- the client's own sample calls (Sarvam transcripts of audio2/audio3) ----

def test_shop_name_is_a_name(client, client_catalogue):
    reply = say(client, session(client), "शर्मा मेडिकल खरसौत कला")["assistant_text"]
    assert reply.startswith("धन्यवाद शर्मा मेडिकल खरसौत कला जी।")


def test_client_sample_list_valentas_and_nebistar(client, client_catalogue):
    voice = session(client)
    say(client, voice, "शर्मा मेडिकल")
    first = say(client, voice, "वेलेंटा फिफ्टी के 50 पत्ते।")
    assert cart(first) == [("MED-105837", 50, "STRIP")]
    listed = say(client, voice, (
        "वेलेंटास 100 के 20 पत्ते, वेलेंटास 200 के 20 पत्ते, नेबी स्टार ढाई के 50 पत्ते, "
        "नेबी स्टार 5 के 50 पत्ते, नेबी स्टार टी के 30 पत्ते।"
    ))
    assert "VALENTAS 200 हमारी लिस्ट में नहीं है। VALENTAS 100MG चाहिए, 25MG या 50MG?" in listed["assistant_text"]
    assert "NEBISTAR 2.5 हमारी लिस्ट में नहीं है" in listed["assistant_text"]  # said with the list
    rest = say(client, voice, "25")
    assert sorted(cart(rest)) == sorted([
        ("MED-105837", 50, "STRIP"), ("MED-105835", 20, "STRIP"), ("MED-105836", 20, "STRIP"),
        ("MED-105671", 50, "STRIP"), ("MED-105673", 30, "STRIP"),
    ])
    say(client, voice, "नहीं")
    assert say(client, voice, "हाँ")["status"] == "CONFIRMED"


def test_client_sample_duphalac_and_syrup_choice(client, client_catalogue):
    voice = session(client)
    two = say(client, voice, "ड्यूफालेक 150 एमएल की चार बोतल, ड्यूफालेक 250 एमएल की चार बोतल")
    assert cart(two) == [("MED-100034", 4, "BOTTLE"), ("MED-100035", 4, "BOTTLE")]
    asked = say(client, voice, "चिटानिल टीएम 25 के तीन पत्ते, मैक्स्ट्रा पी सिरप दो बोतल")
    assert "MAXTRA P DS SYRUP चाहिए या SYRUP?" in asked["assistant_text"]
    assert "CETANIL TM 25 की 3 स्ट्रिप जोड़ दी" in asked["assistant_text"]
    final = cart(say(client, voice, "दूसरा"))
    assert ("MED-102087", 3, "STRIP") in final and ("MED-102604", 2, "BOTTLE") in final


@pytest.mark.parametrize("heard,expected", [
    ("ड्यूफाल एक 450 एमएल की एक बॉटल", [("MED-100036", 1, "BOTTLE")]),
    ("ब्रूफेन 201 पत्ता", [("MED-00013", 1, "STRIP")]),
    ("कैलपोल सिरप 250 एक बोतल", [("MED-103167", 1, "BOTTLE")]),
    ("Livo Set सिरप एक बोतल", [("MED-105891", 1, "BOTTLE")]),
    ("Limsi Zinc के दो पत्ते", [("MED-106649", 2, "STRIP")]),
    ("कॉम्बी फ्लेम सिरप दो बोतल", [("MED-107150", 2, "BOTTLE")]),
    ("एलेग्रा एम दुपत्ते", [("MED-107122", 2, "STRIP")]),
    ("नेबी स्टार 5 के 50 पत्ते", [("MED-105671", 50, "STRIP")]),
    ("दो स्ट्रिप बुफेन 400 चाहिए।", [("MED-00014", 2, "STRIP")]),
])
def test_sarvam_ways_of_writing(client, client_catalogue, heard, expected):
    assert cart(say(client, session(client), heard)) == expected


def test_near_name_is_asked_yes_no(client, client_catalogue):
    voice = session(client)
    asked = say(client, voice, "Pantha said, three strips please.")
    assert asked["assistant_text"] == "Do you want 3 strips of PANTOCID TAB? Please say yes or no."
    assert cart(say(client, voice, "yes")) == [("MED-105058", 3, "STRIP")]


# ---- the client's test calls, 2026-11-22 -------------------------------------

def test_list_with_medicines_outside_the_demo(client, client_catalogue):
    result = say(client, session(client), (
        "Rapid D ke do patte, Sumo Cold ke do patte, Texon OF ke teen patte, GTM XL ki do bottle."
    ))
    text = result["assistant_text"]
    assert "RAPID D हमारी लिस्ट में नहीं मिली" in text and "GTM XL हमारी लिस्ट में नहीं मिली" in text
    assert cart(result) == [("MED-100569", 2, "STRIP"), ("MED-100577", 3, "STRIP")]


def test_list_said_during_a_question_and_bas_finishes(client, client_catalogue):
    voice = session(client)
    asked = say(client, voice, "मेक्स्टापी की दो बॉटल")
    assert asked["assistant_text"] == "MAXTRA P DS SYRUP चाहिए या SYRUP?"
    listed = say(client, voice, "शिरोम पाँच सौ के तीन पत्ते, वेलेंटास फिफ्टी के दो पत्ते, बीका शूल के तीन पत्ते।")
    assert cart(listed) == [("MED-00016", 3, "STRIP"), ("MED-105837", 2, "STRIP"), ("MED-106842", 3, "BOTTLE")]
    say(client, voice, "Maxtrapi syrup")
    readback = say(client, voice, "बस")
    assert "सही हो तो कन्फर्म कहें" in readback["assistant_text"]
    assert say(client, voice, "कन्फर्म")["status"] == "CONFIRMED"


def test_other_script_asks_to_repeat_and_late_name_is_saved(client, client_catalogue, db_session):
    voice = session(client)
    assert say(client, voice, "ਹਾਂ।")["assistant_text"].startswith("माफ़ कीजिए, साफ़ सुनाई नहीं दिया।")
    say(client, voice, "Brufen 400")
    assert say(client, voice, "Hello")["assistant_text"] == "BRUFEN 400MG की कितनी स्ट्रिप चाहिए?"
    named = say(client, voice, "मेरा नाम नितिन प्रजापति है।")
    assert named["assistant_text"].startswith("धन्यवाद नितिन प्रजापति जी। BRUFEN 400MG")
    say(client, voice, "दो")
    say(client, voice, "बस")
    say(client, voice, "हाँ")
    assert db_session.query(Order).one().customer_name == "नितिन प्रजापति"


def test_continuous_list_is_one_draft_then_confirmed(client, client_catalogue, db_session):
    voice = session(client)
    listed = say(client, voice, "Brufen 200 ki 2 strips, Dolo 650 ki 3 strips aur Arachitol ki 1 bottle, bas.")
    assert cart(listed) == [("MED-00013", 2, "STRIP"), ("MED-104706", 3, "STRIP")]
    assert "ARACHITOL" in listed["assistant_text"].upper()
    assert listed["status"] != "CONFIRMED" and db_session.query(Order).count() == 0
    assert "कन्फर्म" in say(client, voice, "बस")["assistant_text"]
    assert say(client, voice, "हाँ")["status"] == "CONFIRMED"
    assert db_session.query(Order).count() == 1


# ---- call recording 2026-12-07: six medicines said in one breath ------------
# The caller listed DOLO 650, SORBILINE, DEXORANGE, CREMAFFIN PLUS, CREMAFFIN
# "FRESH" and DUPHALAC 200ML, then "ओके, कंप्लीट". Only CREMAFFIN PLUS was
# added (with 2 bottles instead of 3). Every medicine in the list must be
# handled: listed ones added or asked, the rest said to be not in the list.

DOLO_2 = ("MED-104706", 2, "STRIP")
CREMAFFIN_PLUS_3 = ("MED-00023", 3, "BOTTLE")
DUPHALAC_250_3 = ("MED-100035", 3, "BOTTLE")


@pytest.mark.parametrize("heard", [
    # commas, the shape Sarvam usually writes
    "डोलो 650 दो पत्ते, सोरबिलाइन तीन, डेक्सोरेंज सिरप दो, क्रेमाफिन प्लस की तीन बोतल, "
    "डुफालेक 200 एमएल की तीन, ओके कंप्लीट",
    # no commas at all
    "डोलो 650 के दो पत्ते सोरबिलाइन के तीन डेक्सोरेंज सिरप दो क्रेमाफिन प्लस की तीन बोतल "
    "डुफालेक 200 एमएल की तीन ओके कंप्लीट",
])
def test_recording_whole_list_is_handled(client, client_catalogue, db_session, heard):
    voice = session(client)
    listed = say(client, voice, heard)
    text = listed["assistant_text"]
    assert "DOLO 650 की 2 स्ट्रिप जोड़ दी" in text
    assert "सोरबिलाइन हमारी लिस्ट में नहीं मिली" in text
    assert "डेक्सोरेंज हमारी लिस्ट में नहीं मिली" in text
    assert "CREMAFFIN PLUS SYRUP 225ML की 3 बोतल जोड़ दी" in text
    # 200ML is not listed: the size is asked, never guessed.
    assert text.endswith("DUPHALAC SYRUP 150ML चाहिए, 250ML या 450ML?")
    added = say(client, voice, "250")
    assert cart(added) == [DOLO_2, CREMAFFIN_PLUS_3, DUPHALAC_250_3]
    assert "3 आइटम" in added["assistant_text"]
    readback = say(client, voice, "बस")["assistant_text"]
    assert "सही हो तो कन्फर्म" in readback and db_session.query(Order).count() == 0
    assert say(client, voice, "हाँ")["status"] == "CONFIRMED"
    assert {(l.medicine_id, l.quantity) for l in db_session.query(Order).one().line_items} == {
        (DOLO_2[0], 2), (CREMAFFIN_PLUS_3[0], 3), (DUPHALAC_250_3[0], 3)}


@pytest.mark.parametrize("heard", [
    "डोलो 650 के दो पत्ते, क्रेमाफिन प्लस की तीन, डुफालेक 250 की तीन",   # count with no unit
    "डोलो 650 पत्ते दो, क्रेमाफिन प्लस बोतल तीन, डुफालेक 250 बोतल तीन",  # unit before count
    "दोलू 650 के दो पत्ते, क्रीमा फिन प्लस की तीन बोतल, दफालेग 250 की तीन बोतल",  # recording spellings
])
def test_recording_list_shapes_add_every_item(client, client_catalogue, heard):
    assert cart(say(client, session(client), heard)) == [DOLO_2, CREMAFFIN_PLUS_3, DUPHALAC_250_3]


def test_recording_variant_question_keeps_the_rest_of_the_list(client, client_catalogue):
    voice = session(client)
    asked = say(client, voice, "डोलो 650 के दो पत्ते क्रेमाफिन की तीन बोतल डुफालेक 250 की तीन बोतल")
    assert asked["assistant_text"].endswith("CREMAFFIN MINT PLAIN चाहिए, MIXED FRUIT या PLUS?")
    # The caller's own choice; the 3 bottles said with the name are kept.
    assert cart(say(client, voice, "प्लस")) == [DOLO_2, CREMAFFIN_PLUS_3, DUPHALAC_250_3]


@pytest.mark.parametrize("heard", ["दोलू 650", "क्रीमा फिन", "दफालेग", "duphalic", "creamofin", "डुफलक"])
def test_recording_spellings_are_heard(client, client_catalogue, heard):
    reply = say(client, session(client), heard)["assistant_text"]
    assert "हमारी लिस्ट में नहीं" not in reply and "नहीं मिली" not in reply


# Real Sarvam transcript of the recording: strengths come back as Hindi words.
def test_recording_sarvam_words_for_strengths(client, client_catalogue):
    voice = session(client)
    heard = ("डोलो साढ़े छे सौ के दो पत्ते, सर्फाइशन तीन, डेक्सो रेंज सायरप दो, क्रीमाफिन प्लस की तीन बटल, "
             "डुफलक ढाई सौ एमएल की तीन, ओके कंप्लीट।")
    reply = say(client, voice, heard)
    text = reply["assistant_text"]
    assert "सर्फाइशन हमारी लिस्ट में नहीं मिली" in text and "डेक्सो रेंज सायरप हमारी लिस्ट में नहीं मिली" in text
    assert cart(reply) == [DOLO_2, CREMAFFIN_PLUS_3, DUPHALAC_250_3]


def test_spoken_hundreds_become_strength_digits():
    from app.services.voice_service import VoiceService
    convert = VoiceService.__new__(VoiceService)._spoken_hundreds_to_digits
    assert convert("साढ़े छे सौ") == "650"
    assert convert("डेढ़ सौ एमएल") == "150 एमएल"
    assert convert("ढाई सौ") == "250"
    assert convert("सवा तीन सौ") == "325" and convert("पौने पांच सौ") == "475"
    assert convert("साढ़े छे") == "साढ़े छे"  # no hundreds: left for the fraction rule


def test_sarvam_spellings_from_the_18_45_call(client, client_catalogue):
    # Live call 2026-12-11 18:45: ATORFIT and AMLODAC as Sarvam wrote them.
    for spoken, medicine_id in (("आट्रोफेड 10 के 5 पत्ते", "MED-00070"), ("आट्रोफेट 20 के 5 पत्ते", "MED-00071"),
                                ("एट्रोफिट 5 के 5 पत्ते", "MED-00072"), ("एमलोडोक 5 के 5 पत्ते", "MED-00031")):
        voice = session(client)
        say(client, voice, "मेरा नाम टेस्ट है।")
        assert cart(say(client, voice, spoken)) == [(medicine_id, 5, "STRIP")], spoken


# ---- live call 2026-12-10 ----------------------------------------------------

def test_dolo_heard_as_22650(client, client_catalogue):
    added = say(client, session(client), "22650 5 पत्ते")
    assert cart(added) == [("MED-00025", 5, "STRIP")]


def test_count_for_item_already_in_order_is_added_with_the_total_and_other_question_is_kept(client, client_catalogue):
    """Live call 2026-12-10: BRUFEN 400 x3 grew to 8 strips through later
    answers while the caller heard "2 जोड़ दी", and "400" said while CORFLAM's
    bottles were asked dropped CORFLAM. A new count is added (owner's decision
    2026-12-11) and the caller hears the new total."""
    voice = session(client)
    say(client, voice, "मेरा नाम टेस्ट है")
    say(client, voice, "ब्रूफेन 200 के 5 पत्ते, ब्रूफेन 400 के 3 पत्ते")
    asked = say(client, voice, "कोरफ्लैम सस्पेंशन 60 ml")
    assert "CORFLAM" in asked["assistant_text"] and "बोतल" in asked["assistant_text"]
    say(client, voice, "400")
    changed = say(client, voice, "2")
    assert "BRUFEN 400MG की 2 स्ट्रिप और जोड़ दी, अब कुल 5 स्ट्रिप" in changed["assistant_text"]
    assert "CORFLAM" in changed["assistant_text"]
    assert ("MED-00014", 5, "STRIP") in cart(changed)
    done = say(client, voice, "2")
    assert sorted(cart(done)) == [("MED-00006", 2, "BOTTLE"), ("MED-00013", 5, "STRIP"), ("MED-00014", 5, "STRIP")]


def test_cream_is_counted_in_pieces_not_strips(client, client_catalogue):
    """Live call 2026-12-10: CERATOP CREAM was asked "1 स्ट्रिप?" and saved as "1 गोली"."""
    voice = session(client)
    say(client, voice, "मेरा नाम टेस्ट है")
    asked = say(client, voice, "सेरेटॉप क्रीम की एक ट्यूब")
    assert "CERATOP CREAM 100GM की 1 यूनिट" in asked["assistant_text"]
    assert "स्ट्रिप" not in asked["assistant_text"]
    added = say(client, voice, "हाँ")
    assert cart(added) == [("MED-00057", 1, "UNIT")], added["assistant_text"]
    # पत्ते for a cream: the unit is never changed silently (pack_rules); the
    # caller is told it comes in pieces and the count is asked again.
    asked = say(client, voice, "सेरेटॉप क्रीम के 2 पत्ते")
    assert asked["assistant_text"] == "CERATOP CREAM 100GM पत्ते में नहीं आती, पीस में आती है। कितने पीस चाहिए?"
    # A new count is added to the line, and the total is said (owner's
    # decision 2026-12-11).
    changed = say(client, voice, "2")
    assert "2 यूनिट और जोड़ दी, अब कुल 3 यूनिट" in changed["assistant_text"]
    assert "स्ट्रिप" not in changed["assistant_text"] and "गोली" not in changed["assistant_text"]
    assert cart(changed) == [("MED-00057", 3, "UNIT")], changed["assistant_text"]


def test_safi_heard_as_shasi(client, client_catalogue):
    voice = session(client)
    say(client, voice, "मेरा नाम टेस्ट है")
    added = say(client, voice, "Shasi 100 ml ki 2 bottle")
    assert cart(added) == [("MED-00049", 2, "BOTTLE")], added["assistant_text"]


# Client calls 2026-12-10: three spoken lists, none of which became an order.
# The list is cut at the commas here (the live call uses the Sarvam extractor).
class _CommaSplit:
    def extract(self, text):
        parts = [p.strip(" .।") for p in re.split(r"[,।]", text)]
        return [p for p in parts if p] if len(parts) > 1 else None


def _split_lists(monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "voice_order_extractor", "sarvam")
    monkeypatch.setattr("app.services.voice_service.build_order_extractor", lambda _s: _CommaSplit())


def test_call_2026_12_10_list_with_counts_said_without_units(client, client_catalogue, monkeypatch):
    _split_lists(monkeypatch)
    voice = session(client)
    r = say(client, voice, "एम्लोडेक सी एच के 6 पत्ते, ए.पी. ड्रॉप डी एम वाले 2, एटोरफिट सी वी 20 के 2, "
                           "सेराटॉप लोशन 2, क्लियरज मैक्स 2, क्रीमाफिन फ्रेश 2, डिस्पिरिन 2, पैरासेट 2, साफी 100 एम एल 2।")
    assert sorted(cart(r)) == sorted([
        ("MED-00033", 6, "STRIP"), ("MED-00063", 2, "BOTTLE"), ("MED-00074", 2, "STRIP"),
        ("MED-00059", 2, "UNIT"), ("MED-00062", 2, "UNIT"), ("MED-00024", 2, "STRIP"),
        ("MED-00027", 2, "STRIP"), ("MED-00002", 2, "STRIP"), ("MED-00049", 2, "BOTTLE"),
    ]), r["assistant_text"]
    assert "नहीं मिली" not in r["assistant_text"]


def test_call_2026_12_10_every_amlodac_line_by_its_letters(client, client_catalogue, monkeypatch):
    _split_lists(monkeypatch)
    voice = session(client)
    r = say(client, voice, "एमलोडेक्स 10 के 10 पत्ते, एमलोडेक्स 5 के 5 पत्ते, एमलोडेक्स एटी के 5 पत्ते, "
                           "एमलोडेक्स सी एच के 5 पत्ते, एमलोडेक्स डी के 5 पत्ते, एमलोडेक्स एम 50 के 5 पत्ते, "
                           "एनाफार्टन सिरप 30 एम एल की 4 बोतल, एनाफार्टन टैबलेट 5 पत्ते।")
    assert sorted(cart(r)) == sorted([
        ("MED-00030", 10, "STRIP"), ("MED-00031", 5, "STRIP"), ("MED-00032", 5, "STRIP"),
        ("MED-00033", 5, "STRIP"), ("MED-00034", 5, "STRIP"), ("MED-00035", 5, "STRIP"),
        ("MED-00009", 4, "BOTTLE"), ("MED-00010", 5, "STRIP"),
    ]), r["assistant_text"]


def test_call_2026_12_10_first_list(client, client_catalogue, monkeypatch):
    _split_lists(monkeypatch)
    voice = session(client)
    r = say(client, voice, "एम्लोडिक टेन के 2 पत्ते, एनाफोर्टन टेबलेट के 2 पत्ते, एटोर्वा 5 के 3 पत्ते, "
                           "एटोरफिट सीवी 20 के 2 पत्ते, क्रीमाफिन मिंट 2 बोतल, डिस्प्रिन के 3 पत्ते, "
                           "से साफी 100 एम एल की 2, थायरोलार्म 112 नंबर की 2।")
    assert ("MED-00074", 2, "STRIP") in cart(r)  # CV 20/75, never ATORFIT 20 x 20 strips
    assert ("MED-00049", 2, "BOTTLE") in cart(r) and len(cart(r)) == 7
    # A misheard name is offered, never added unasked; a 100-tablet bottle is a bottle.
    assert "THYRONORM BOTT 112MG की 2 बोतल चाहिए" in r["assistant_text"]
    r = say(client, voice, "हाँ")
    assert ("MED-00053", 2, "BOTTLE") in cart(r) and len(cart(r)) == 8


@pytest.mark.parametrize("text,expected", [
    ("डिस्पिरिन 2", ("MED-00027", 2, "STRIP")),
    ("पैरासेट 2", ("MED-00002", 2, "STRIP")),
    ("साफी 100 एम एल की 2", ("MED-00049", 2, "BOTTLE")),
    ("सेराटॉप लोशन 2", ("MED-00059", 2, "UNIT")),
    ("क्लियरज मैक्स 2", ("MED-00062", 2, "UNIT")),
    ("एक्वाल्यू ड्रॉप 10 एम एल की 5 डब्बे", ("MED-00068", 5, "BOX")),
])
def test_count_without_unit_is_the_count_not_a_strength(client, client_catalogue, text, expected):
    r = say(client, session(client), text)
    assert cart(r) == [expected], r["assistant_text"]


def test_number_that_is_a_strength_is_still_a_strength(client, client_catalogue):
    r = say(client, session(client), "एटोरफिट 20")
    assert "ATORFIT 20" in r["assistant_text"] and "20 स्ट्रिप" not in r["assistant_text"] and cart(r) == []


@pytest.mark.parametrize("reply,expected", [
    ("सी एच वाली", "MED-00033"), ("पी एच वाली", "MED-00033"), ("एटी वाली", "MED-00032"),
    ("एम 50 वाली", "MED-00035"), ("तीसरी वाली", "MED-00032"),
])
def test_brand_question_lists_every_line_and_takes_letters(client, client_catalogue, reply, expected):
    voice = session(client)
    r = say(client, voice, "एम्लोडेक 2 पत्ते")
    assert all(f"AMLODAC {v}" in r["assistant_text"] for v in ("10", "5", "AT", "CH", "D", "M 50"))
    r = say(client, voice, reply)
    assert cart(r) == [(expected, 2, "STRIP")], r["assistant_text"]


def test_new_medicine_during_a_question_is_added_and_question_kept(client, client_catalogue):
    voice = session(client)
    say(client, voice, "एम्लोडेक 2 पत्ते")
    r = say(client, voice, "एक्वाल्यू ड्रॉप 10 एम एल की 5 डब्बे")
    assert cart(r) == [("MED-00068", 5, "BOX")] and "AMLODAC" in r["assistant_text"]


def test_please_repeat_keeps_a_hindi_call_in_hindi(client, client_catalogue):
    voice = session(client)
    say(client, voice, "एम्लोडेक 2 पत्ते")
    r = say(client, voice, "Please repeat.")
    assert "Which" not in r["assistant_text"] and "AMLODAC" in r["assistant_text"]
