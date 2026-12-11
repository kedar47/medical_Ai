"""Live call 2026-12-10, replayed through the same entry point Plivo uses
(VoiceSessionService.process_text via /voice/sessions/{id}/turns).

Each turn asserts the stored cart, the open question (its exact offered
medicine IDs) and the unresolved list, not only the spoken reply."""
import json

import pytest

from app.database.models import Order, VoiceSession
from tests.test_catalogue_all_rows import catalogue, live_cart, say, start  # noqa: F401


def state(db_session, voice):
    db_session.expire_all()
    raw = db_session.query(VoiceSession).filter_by(voice_session_id=voice["voice_session_id"]).one().state_json
    return json.loads(raw)


def offered(st):
    return [c["medicine_id"] for c in (st.get("pending") or {}).get("candidates", [])]


AT, CH, TEN, FIVE, D, M50 = "MED-00032", "MED-00033", "MED-00030", "MED-00031", "MED-00034", "MED-00035"
THYRO_12_5 = "MED-00054"


def test_exact_call_sequence(client, catalogue, db_session):
    voice = start(client)
    # 1. two AMLODAC variants spelled in Devanagari letters: both added, CH never 10/5
    r = say(client, voice, "एम्लोडेक एटी के 5 पत्ते, एम्लोडेक सी एच के 5 पत्ते")
    st = state(db_session, voice)
    assert live_cart(db_session, voice) == [(AT, 5), (CH, 5)], r["assistant_text"]
    assert st["pending"] is None and st["open"] == [] and st["unresolved"] == []
    # 2. THYRONORM 12.5 is a listed decimal strength: added, not dropped
    r = say(client, voice, "थायरोनॉर्म 12.5 के 5 पत्ते")
    assert live_cart(db_session, voice) == [(AT, 5), (CH, 5), (THYRO_12_5, 5)], r["assistant_text"]
    # 3. an ordinal with no open choice: asked, never searched or added
    r = say(client, voice, "पहली वाली")
    st = state(db_session, voice)
    assert live_cart(db_session, voice) == [(AT, 5), (CH, 5), (THYRO_12_5, 5)]
    assert st["pending"] is None and st["unresolved"] == []
    assert "विकल्प" in r["assistant_text"]
    # 4. A bare "नहीं" while collecting (the old "anything else, or confirm?"
    # is no longer asked): asked once whether the order is complete; no
    # read-back yet, cart unchanged.
    r = say(client, voice, "नहीं")
    assert "क्या ऑर्डर पूरा हो गया?" in r["assistant_text"] and "आपके ऑर्डर में" not in r["assistant_text"]
    assert live_cart(db_session, voice) == [(AT, 5), (CH, 5), (THYRO_12_5, 5)]
    # 5./6. number + ordinal with no open choice: no phantom NOT_FOUND, no add
    for text in ("3, तीसरी वाली के 5 पत्ते जोड़ो", "तीसरी वाली दवाई है"):
        r = say(client, voice, text)
        st = state(db_session, voice)
        assert st["unresolved"] == [], r["assistant_text"]
        assert "लिस्ट में नहीं" not in r["assistant_text"]
        assert live_cart(db_session, voice) == [(AT, 5), (CH, 5), (THYRO_12_5, 5)]
    assert db_session.query(Order).count() == 0


def test_brand_alone_offers_every_variant_and_keeps_the_count(client, catalogue, db_session):
    voice = start(client)
    say(client, voice, "एम्लोडेक के 5 पत्ते")
    assert offered(state(db_session, voice)) == [TEN, FIVE, AT, CH, D, M50]
    r = say(client, voice, "4, चौथी वाली")  # number + matching ordinal: one pick
    assert live_cart(db_session, voice) == [(CH, 5)], r["assistant_text"]


@pytest.mark.parametrize("answer,expected", [
    ("3, तीसरी वाली", AT), ("option 3 ke 5 patte", AT), ("चौथी वाली के 5 पत्ते", CH), ("1", TEN),
])
def test_pick_resolves_by_offered_id(client, catalogue, db_session, answer, expected):
    voice = start(client)
    say(client, voice, "एम्लोडेक के 5 पत्ते")
    say(client, voice, answer)
    assert live_cart(db_session, voice) == [(expected, 5)]


def test_conflicting_number_and_ordinal_is_asked(client, catalogue, db_session):
    voice = start(client)
    say(client, voice, "एम्लोडेक के 5 पत्ते")
    say(client, voice, "2, तीसरी वाली")
    st = state(db_session, voice)
    assert live_cart(db_session, voice) == [] and offered(st) == [TEN, FIVE, AT, CH, D, M50]


def test_new_medicine_interrupts_stale_menu_and_menu_stays(client, catalogue, db_session):
    voice = start(client)
    say(client, voice, "एम्लोडेक के 5 पत्ते")
    r = say(client, voice, "थायरोनॉर्म 12.5 के 5 पत्ते")
    assert live_cart(db_session, voice) == [(THYRO_12_5, 5)], r["assistant_text"]
    st = state(db_session, voice)
    assert offered(st) == [TEN, FIVE, AT, CH, D, M50]  # asked again, not dropped
    say(client, voice, "तीसरी वाली")
    assert live_cart(db_session, voice) == [(AT, 5), (THYRO_12_5, 5)]


def test_brand_without_strength_interrupts_a_pending_question(client, catalogue, db_session):
    voice = start(client)
    say(client, voice, "brufen के दो पत्ते")
    r = say(client, voice, "thyronorm 12.5 के दो पत्ते")
    assert (THYRO_12_5, 2) in live_cart(db_session, voice), r["assistant_text"]


def test_no_skips_only_the_asked_item_and_names_it(client, catalogue, db_session):
    voice = start(client)
    say(client, voice, "dolo 650 के दो पत्ते")
    say(client, voice, "एम्लोडेक के 5 पत्ते")
    r = say(client, voice, "नहीं")
    assert "AMLODAC-10" not in r["assistant_text"] and "AMLODAC" in r["assistant_text"].upper()
    st = state(db_session, voice)
    assert st["pending"] is None and live_cart(db_session, voice) == [("MED-00025", 2)]


def test_out_of_range_pick_adds_nothing(client, catalogue, db_session):
    voice = start(client)
    say(client, voice, "brufen के दो पत्ते")
    say(client, voice, "चौथी वाली")
    assert live_cart(db_session, voice) == [] and offered(state(db_session, voice)) == ["MED-00013", "MED-00014", "MED-00015"]


def test_multi_item_then_confirm_saves_exactly_once(client, catalogue, db_session):
    voice = start(client)
    say(client, voice, "एम्लोडेक एटी के 5 पत्ते, थायरोनॉर्म 12.5 के 5 पत्ते और एपड्रॉप डीएम की दो बोतल")
    assert live_cart(db_session, voice) == [(AT, 5), (THYRO_12_5, 5), ("MED-00063", 2)]
    assert "कन्फर्म" in say(client, voice, "बस इतना ही")["assistant_text"]
    assert say(client, voice, "हाँ कन्फर्म करो")["status"] == "CONFIRMED"
    say(client, voice, "हाँ")
    db_session.expire_all()
    orders = db_session.query(Order).all()
    assert len(orders) == 1
    assert sorted((i.medicine_id, i.quantity) for i in orders[0].line_items) == [("MED-00032", 5), ("MED-00054", 5), ("MED-00063", 2)]


@pytest.mark.parametrize("spoken,expected", [
    ("एम्लोडेक एटी", AT), ("एम्लोडेक सी एच", CH), ("एम्लोडेक डी", D), ("एम्लोडेक एम 50", M50),
    ("एपड्रॉप डीएम", "MED-00063"), ("एपड्रॉप पीडी", "MED-00065"), ("एटोरफिट सीवी 20", "MED-00074"),
    ("थायरोनॉर्म 125", "MED-00055"), ("एटोर्वा गोल्ड 20", "MED-00037"), ("एटोर्वा 20", "MED-00040"),
])
def test_devanagari_letters_and_brands(client, catalogue, db_session, spoken, expected):
    voice = start(client)
    unit = "की दो बोतल" if "ड्रॉप" in spoken else "के दो पत्ते"
    r = say(client, voice, f"{spoken} {unit}")
    assert live_cart(db_session, voice) == [(expected, 2)], r["assistant_text"]


def test_name_with_a_brand_word_is_not_rewritten(client, catalogue):
    r = say(client, start(client), "मेरा नाम सफी है")
    assert "सफी" in r["assistant_text"]


# ---- second live call 2026-12-10 (11:04), Sarvam transcripts as heard ------

def test_misheard_brand_spelling_with_same_sound_skeleton(client, catalogue, db_session):
    # "एमलडॉक" (not in the spelling list) has AMLODAC's exact sound skeleton.
    voice = start(client)
    r = say(client, voice, "मुझे एम एमलडॉक एटी 5 पत्ते, एमलडॉक 5 5 पत्ते, एमलडॉक 10 5 पत्ते, एमलडॉक सी एच 5 पत्ते।")
    assert live_cart(db_session, voice) == [(TEN, 5), (FIVE, 5), (AT, 5), (CH, 5)], r["assistant_text"]
    st = state(db_session, voice)
    assert st["pending"] is None and st["open"] == [] and st["unresolved"] == []


@pytest.mark.parametrize("word", ["काफी", "कॉफी"])
def test_ordinary_hindi_word_is_never_rewritten_to_a_brand(client, catalogue, db_session, word):
    # "काफी" ("quite") sounds like SAFI: only a question, never a direct add.
    voice = start(client)
    say(client, voice, f"{word} 100 ml की 5 बोतल ऐड कर दो।")
    assert live_cart(db_session, voice) == []


@pytest.mark.parametrize("answer", [
    "काफी 100 एम एल सिरप 5 बोतल ऐड कर दो।", "100 एमएल की 5 बोतल", "100 एम.एल. की 5 बोतल", "साफी 100 ml की 5 बोतल",
])
def test_size_answer_picks_the_offered_option(client, catalogue, db_session, answer):
    voice = start(client)
    say(client, voice, "काफी तो एम एल।")
    assert offered(state(db_session, voice)) == ["MED-00049", "MED-00050", "MED-00051"]
    r = say(client, voice, answer)
    assert live_cart(db_session, voice) == [("MED-00049", 5)], r["assistant_text"]
    st = state(db_session, voice)
    assert st["pending"] is None and st["open"] == []  # never asked again


def test_answered_family_question_is_not_asked_again(client, catalogue, db_session):
    voice = start(client)
    say(client, voice, "safi")                                   # 100 / 200 / 500 asked
    say(client, voice, "dolo 650 के दो पत्ते")                    # interrupts; SAFI parked
    say(client, voice, "safi 200 ml की दो बोतल")                   # answered another way
    st = state(db_session, voice)
    assert live_cart(db_session, voice) == [("MED-00025", 2), ("MED-00050", 2)]
    assert st["pending"] is None and st["open"] == []


def test_ordinal_during_yes_no_question_reasks_it(client, catalogue, db_session):
    voice = start(client)
    asked = say(client, voice, "आयरनॉर्म 12.5 के 5 पत्ते जोड़ दो।")["assistant_text"]
    assert "THYRONORM 12.5MG" in asked and live_cart(db_session, voice) == []
    r = say(client, voice, "पहली वाली के 5 पत्ते जोड़ दो।")
    st = state(db_session, voice)
    assert offered(st) == [THYRO_12_5] and st["unresolved"] == [], r["assistant_text"]
    say(client, voice, "हाँ।")
    assert live_cart(db_session, voice) == [(THYRO_12_5, 5)]


@pytest.mark.parametrize("noise", ["87200 एमएल, 5 है, 5 जोड़ दें, 5।", "Hoon.", "मुझे 3700 एम.एल. सिरप।"])
def test_noise_is_never_read_back_as_a_medicine(client, catalogue, db_session, noise):
    voice = start(client)
    say(client, voice, "dolo 650 के दो पत्ते")
    say(client, voice, noise)
    assert state(db_session, voice)["unresolved"] == []
    assert live_cart(db_session, voice) == [("MED-00025", 2)]
