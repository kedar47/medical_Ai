"""Continuous dictation of 1-20+ medicines against the client demo list.

Generic, not tied to one recording: every listed medicine said must end up in
the cart with its own count, every off-list one must be named, and nothing is
added without the caller's choice. Texts are written the way Sarvam returns
phone speech (Hindi in Devanagari, English names in English letters).
"""
import pytest

from app.database.models import Order
from test_client_demo import cart, client_catalogue, say, session  # noqa: F401

# (spoken name, medicine_id, unit). Each name has one pack in the list, or
# says its variant, so no question is needed.
LISTED = [
    ("डोलो 650", "MED-104706", "STRIP"),
    ("क्लोमिन", "MED-00003", "STRIP"),
    ("सेरोम 500", "MED-00016", "STRIP"),
    ("डाइजीन", "MED-100031", "STRIP"),
    ("पैंटोसिड", "MED-105058", "STRIP"),
    ("सैरिडॉन", "MED-106998", "STRIP"),
    ("डिस्प्रिन", "MED-107061", "STRIP"),
    ("ब्रूफेन 400", "MED-00014", "STRIP"),
    ("ब्रूफेन 200", "MED-00013", "STRIP"),
    ("ऑगमेंटिन 625", "MED-103153", "STRIP"),
    ("बिकोसूल", "MED-106842", "BOTTLE"),
    ("कॉम्बिफ्लेम सिरप", "MED-107150", "BOTTLE"),
]
COUNTS = ["एक", "दो", "तीन", "चार", "पांच"]


def _resolve_ids(client):
    """IDs for rows written as None above, looked up from the cart."""
    for index, (name, medicine_id, unit) in enumerate(LISTED):
        if medicine_id is None:
            items = cart(say(client, session(client), f"{name} के दो पत्ते"))
            assert len(items) == 1, (name, items)
            LISTED[index] = (name, items[0][0], unit)


def _spoken(n, style):
    pack = {"STRIP": "पत्ते", "BOTTLE": "बोतल"}
    items = [LISTED[i % len(LISTED)] for i in range(n)]
    phrases = [f"{name} के {COUNTS[i % len(COUNTS)]} {pack[unit]}" for i, (name, _, unit) in enumerate(items)]
    joiner = {"commas": ", ", "no_commas": " ", "aur": " और "}[style]
    return joiner.join(phrases) + " बस इतना ही", items


@pytest.mark.parametrize("style", ["commas", "no_commas", "aur"])
@pytest.mark.parametrize("n", [1, 2, 5, 8, 12])
def test_every_listed_medicine_is_added(client, client_catalogue, n, style):
    _resolve_ids(client)
    text, items = _spoken(n, style)
    expected = [(mid, i % len(COUNTS) + 1, unit) for i, (_, mid, unit) in enumerate(items)]
    reply = say(client, session(client), text)
    assert cart(reply) == expected, reply["assistant_text"]
    assert f"{n} आइटम" in reply["assistant_text"] or n == 1


def test_twenty_items_with_repeats_keep_one_line_per_medicine(client, client_catalogue):
    _resolve_ids(client)
    text, items = _spoken(20, "commas")
    reply = say(client, session(client), text)
    final = cart(reply)
    # The 12 medicines are said again in the second half: the order holds
    # each once and never more than 12 lines (no duplicate from a repeat).
    assert {line[0] for line in final} == {mid for _, mid, _ in LISTED}
    assert len(final) == len(LISTED)


def test_available_unavailable_and_ambiguous_in_one_list(client, client_catalogue, db_session):
    voice = session(client)
    asked = say(client, voice, "डोलो 650 के दो पत्ते, क्रोसिन के तीन पत्ते, मोंटेयर के दो पत्ते, "
                               "डाइजीन के एक पत्ता, सोरबिलाइन की दो बोतल")
    text = asked["assistant_text"]
    assert "DOLO 650 की 2 स्ट्रिप जोड़ दी" in text
    assert "क्रोसिन हमारी लिस्ट में नहीं मिली" in text
    assert "MONTAIR" in text and text.endswith("?")  # which MONTAIR: asked, never guessed
    done = say(client, voice, "10 एमजी")
    text = done["assistant_text"]
    assert "सोरबिलाइन हमारी लिस्ट में नहीं मिली" in text
    final = cart(done)
    assert ("MED-104706", 2, "STRIP") in final and ("MED-100031", 1, "STRIP") in final
    assert len(final) == 3 and any(item[1] == 2 for item in final if item[0] not in {"MED-104706", "MED-100031"})
    assert db_session.query(Order).count() == 0


def test_several_questions_in_a_row_keep_the_whole_list(client, client_catalogue):
    voice = session(client)
    first = say(client, voice, "मोंटेयर के दो पत्ते, ब्रूफेन के तीन पत्ते, ऑगमेंटिन के एक पत्ता, डोलो 650 के चार पत्ते")
    assert "MONTAIR" in first["assistant_text"]
    second = say(client, voice, "10 एमजी")
    assert "BRUFEN" in second["assistant_text"]
    third = say(client, voice, "400")
    assert "AUGMENTIN" in third["assistant_text"]
    final = cart(say(client, voice, "625"))
    ids = [item[0] for item in final]
    assert len(final) == 4 and "MED-104706" in ids and "MED-00014" in ids and "MED-103153" in ids
    assert ("MED-104706", 4, "STRIP") in final and ("MED-00014", 3, "STRIP") in final


def test_confirm_during_a_question_names_what_was_left_out(client, client_catalogue, db_session):
    voice = session(client)
    say(client, voice, "डोलो 650 के दो पत्ते, मोंटेयर के दो पत्ते, डाइजीन के एक पत्ता")
    # "बस" to the MONTAIR question drops MONTAIR only; DIGENE, said clearly
    # in the same list, is still handled (Plivo stream, recording R2).
    reply = say(client, voice, "बस")
    assert ("DIGENE" in reply["assistant_text"]) and len(cart(reply)) == 2
    readback = say(client, voice, "बस")["assistant_text"]
    assert "DOLO 650" in readback and "DIGENE" in readback
    assert "ऑर्डर में नहीं जुड़ीं" in readback and ("MONTAIR" in readback or "मोंटेयर" in readback)
    assert db_session.query(Order).count() == 0


def test_names_without_counts_after_commas_are_not_added(client, client_catalogue):
    # Whisper echoing its hint list ("brufen, dolo 650") is not an order.
    reply = say(client, session(client), "ब्रूफेन, डोलो 650")
    assert cart(reply) == []


def test_strengths_are_never_counts_in_a_list(client, client_catalogue):
    reply = say(client, session(client), "डोलो 650 पत्ते दो, ऑगमेंटिन 625 पत्ते एक, बिकोसूल 100 एमएल की दो बोतल")
    assert cart(reply) == [("MED-104706", 2, "STRIP"), ("MED-103153", 1, "STRIP"), ("MED-106842", 2, "BOTTLE")]


def test_same_list_heard_twice_does_not_double_the_order(client, client_catalogue):
    voice = session(client)
    text = "डोलो 650 के दो पत्ते, डाइजीन के एक पत्ता"
    say(client, voice, text)
    again = say(client, voice, text)
    final = cart(again) or cart(say(client, voice, "बस"))
    assert sorted(final) == sorted([("MED-104706", 2, "STRIP"), ("MED-100031", 1, "STRIP")])


# ---- 2026-12-07 (Saaras v4 upgrade): count first, intents, updates --------
DOLO, DIGENE, PANTOCID, BECOSULES, SARIDON, DISPRIN = (
    "MED-104706", "MED-100031", "MED-105058", "MED-106842", "MED-106998", "MED-107061")


@pytest.mark.parametrize("heard, expected", [
    ("मुझे दो पत्ते डोलो 650 और तीन पत्ते डाइजीन चाहिए", [(DOLO, 2, "STRIP"), (DIGENE, 3, "STRIP")]),
    ("दो स्ट्रिप डोलो 650, तीन स्ट्रिप पैंटोसिड, एक बोतल बिकोसूल",
     [(DOLO, 2, "STRIP"), (PANTOCID, 3, "STRIP"), (BECOSULES, 1, "BOTTLE")]),
    ("दो पत्ते डोलो 650 तीन पत्ते सैरिडॉन चार पत्ते डिस्प्रिन",
     [(DOLO, 2, "STRIP"), (SARIDON, 3, "STRIP"), (DISPRIN, 4, "STRIP")]),
])
def test_count_before_name_stays_with_its_own_medicine(client, client_catalogue, heard, expected):
    # The count of one medicine was given to the one before it ("PANTOCID 1 बोतल").
    assert cart(say(client, session(client), heard)) == expected


def _at_readback(client, text="डोलो 650 के दो पत्ते, डाइजीन के एक पत्ता"):
    voice = session(client)
    say(client, voice, text)
    assert "कन्फर्म कहें" in say(client, voice, "बस")["assistant_text"]
    return voice


def test_yes_with_an_add_at_the_readback_adds_and_does_not_confirm(client, client_catalogue, db_session):
    voice = _at_readback(client)
    reply = say(client, voice, "हाँ पैंटोसिड के चार पत्ते भी जोड़ दो")
    assert (PANTOCID, 4, "STRIP") in cart(reply) and len(cart(reply)) == 3
    assert db_session.query(Order).count() == 0
    # The changed order is read back again before it can be placed.
    assert "कन्फर्म कहें" in say(client, voice, "हाँ कन्फर्म")["assistant_text"]
    assert db_session.query(Order).count() == 0


def test_yes_with_cancel_cancels(client, client_catalogue, db_session):
    voice = _at_readback(client)
    reply = say(client, voice, "हाँ कैंसल कर दो")
    assert reply["intent"] == "cancel_order"
    assert db_session.query(Order).count() == 0


def test_yes_with_remove_removes(client, client_catalogue, db_session):
    voice = _at_readback(client)
    reply = say(client, voice, "हाँ डाइजीन हटा दो")
    assert cart(reply) == [(DOLO, 2, "STRIP")]
    assert db_session.query(Order).count() == 0


@pytest.mark.parametrize("change", ["हाँ, डोलो की मात्रा तीन कर दो", "डोलो की मात्रा तीन कर दो",
                                    "डोलो 650 की मात्रा तीन पत्ते कर दो"])
def test_update_count_without_unit_keeps_the_unit(client, client_catalogue, change):
    voice = _at_readback(client)
    reply = say(client, voice, change)
    final = cart(reply) or cart(say(client, voice, "बस"))
    assert (DOLO, 3, "STRIP") in final and (DIGENE, 1, "STRIP") in final


def test_several_updates_in_one_sentence(client, client_catalogue):
    voice = _at_readback(client)
    reply = say(client, voice, "डोलो तीन पत्ते कर दो और डाइजीन दो पत्ते")
    assert "एक ही मात्रा" not in reply["assistant_text"]
    assert sorted(cart(reply)) == sorted([(DOLO, 3, "STRIP"), (DIGENE, 2, "STRIP")])


def test_chained_yes_no_questions_then_order_is_saved(client, client_catalogue, db_session):
    # Saaras v4 wrote DOLO 650 as "दोनो 650" and BRUFEN as "ब्रोफेन": each is
    # asked yes/no, never added on its own.
    voice = session(client)
    first = say(client, voice, "दोनो 650 के चार पत्ते, ब्रोफेन 200 के पांच पत्ते, डाइजीन के एक पत्ता")
    assert cart(first) == [] and "हाँ या नहीं" in first["assistant_text"]
    second = say(client, voice, "हाँ")
    assert "DOLO 650 की 4 स्ट्रिप जोड़ दी" in second["assistant_text"] and "हाँ या नहीं" in second["assistant_text"]
    third = say(client, voice, "हाँ")
    final = cart(third)
    assert sorted(final) == sorted([(DOLO, 4, "STRIP"), ("MED-00013", 5, "STRIP"), (DIGENE, 1, "STRIP")])
    assert "कन्फर्म कहें" in say(client, voice, "बस")["assistant_text"]
    assert db_session.query(Order).count() == 0
    say(client, voice, "हाँ कन्फर्म")
    order = db_session.query(Order).one()
    saved = sorted((line.medicine_id, line.quantity, line.unit) for line in order.line_items)
    assert saved == sorted([(DOLO, 4, "STRIP"), ("MED-00013", 5, "STRIP"), (DIGENE, 1, "STRIP")])


def test_saaras_v4_recording_transcript_never_guesses_dolo(client, client_catalogue):
    # Real Saaras v4 text of the 2026-12-07 recording: "डोलो" heard as "दो,".
    heard = ("दो, 650 के दो पत्ते, सरफासिन तीन, डेक्सो रेंज सिरप दो, क्रीमाफिन प्लस की तीन बोतल, "
             "क्रीमाफिन फ्रेश के दो पत्ते, क्रीमाफिन एनो के दो, ड्यूफोलिक 150 ml की तीन, ओके, कंप्लीट।")
    reply = say(client, session(client), heard)
    assert cart(reply) == []
    assert "DOLO 650" in reply["assistant_text"] and "हाँ या नहीं" in reply["assistant_text"]


@pytest.mark.parametrize("heard, expected", [
    ("ड्यूफालेक सिरप 150 ml की दो बोतल", [("MED-100034", 2, "BOTTLE")]),
    ("डोलो 650 के दो पत्ते, ड्यूफालेक सिरप 150 ml की दो बोतल, डाइजीन के एक पत्ता",
     [(DOLO, 2, "STRIP"), ("MED-100034", 2, "BOTTLE"), (DIGENE, 1, "STRIP")]),
])
def test_strength_with_ml_after_syrup_is_not_a_second_count(client, client_catalogue, heard, expected):
    # Saaras v4 writes "150 ml": "सिरप 150" is the strength, never a count.
    reply = say(client, session(client), heard)
    assert "एक ही मात्रा" not in reply["assistant_text"]
    assert cart(reply) == expected
    assert "DUPHALAC SYRUP 150ML" in reply["assistant_text"]


def test_nameless_fragment_never_swallows_the_next_item(client, client_catalogue):
    voice = session(client)
    asked = say(client, voice, "दो, 650 के दो पत्ते, सरफासिन तीन, डाइजीन के दो पत्ते")
    assert "DOLO 650" in asked["assistant_text"] and cart(asked) == []
    reply = say(client, voice, "हाँ")
    assert "सरफासिन हमारी लिस्ट में नहीं मिली" in reply["assistant_text"]
    assert cart(reply) == [(DOLO, 2, "STRIP"), (DIGENE, 2, "STRIP")]


def test_fraction_strength_is_named_in_the_readback(client, client_catalogue):
    voice = session(client)
    say(client, voice, "डोलो 650 के ढाई पैकेट, ब्रूफेन 200 के तीन पत्ते")
    readback = say(client, voice, "बस")["assistant_text"]
    assert "नहीं जुड़ीं" in readback and "DOLO" in readback.split("आपके ऑर्डर में")[0]


def test_repeated_bas_with_nothing_ordered_ends_the_call(client, client_catalogue, db_session):
    # Plivo stream R5: "बस" again and again got the same question forever.
    voice = session(client)
    say(client, voice, "मुझे ब्रुफ़िन 215 एस 4 स्टेप्स चाहिए।")
    assert "दवा का नाम" in say(client, voice, "बस")["assistant_text"]
    assert say(client, voice, "बस")["intent"] == "end_call"
    assert db_session.query(Order).count() == 0
