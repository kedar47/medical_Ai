"""Live call 2026-12-11 18:45 (call_72ef0dd8): one problem per test.

Texts are as Sarvam wrote them on the call. The golden file holds the whole
call; its "expected_lines" is the caller's real order with units.
"""
import json
from pathlib import Path

from tests.test_request_tracking import catalogue, say, start  # noqa: F401

AMLO_5, AMLO_AT = "MED-00031", "MED-00032"
DOLO_650 = "MED-00025"
ARACHITOL_NANO, THYRONORM_112 = "MED-00012", "MED-00053"
ATORFIT_10, ATORFIT_20 = "MED-00070", "MED-00071"
ATORVA_20, ATORVA_GOLD_20 = "MED-00040", "MED-00037"
GOLDEN = Path(__file__).parent / "golden_calls" / "live_call_2026_12_11_18_45.json"


def lines(session_factory, voice):
    from app.database.models import OrderItem, OrderSession
    with session_factory() as db:
        order = db.query(OrderSession).filter_by(session_id=voice["order_session_id"]).one()
        return sorted([i.medicine_id, i.quantity, i.unit] for i in db.query(OrderItem).filter_by(session_id=order.id))


def test_the_whole_call_gives_the_callers_order(client, catalogue, session_factory):
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    voice = start(client)
    for turn in golden["turns"]:
        say(client, session_factory, voice, turn["say"])
    assert lines(session_factory, voice) == golden["expected_lines"]


# 1. The brand question waits for the end of the list ------------------------

MISHEARD = "एमलोडॉप 5 के 10 पत्ते, एमलोडॉप एटी के 10 पत्ते, डोलो 650 के 2 पत्ते"


def test_clear_items_of_the_list_are_added_before_the_brand_question(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, MISHEARD)
    assert seen["expect"]["cart"] == [[DOLO_650, 2]]
    assert seen["reply"].endswith("क्या आप AMLODAC बोल रहे हैं? हाँ या नहीं बोलें।")
    seen = say(client, session_factory, voice, "हाँ")
    assert seen["expect"]["cart"] == sorted([[DOLO_650, 2], [AMLO_5, 10], [AMLO_AT, 10]])


def test_an_unanswered_brand_question_is_asked_again(client, catalogue, session_factory):
    voice = start(client)
    say(client, session_factory, voice, MISHEARD)
    seen = say(client, session_factory, voice, "सीरोम 500 के 4 पत्ते")
    assert "क्या आप AMLODAC बोल रहे हैं?" in seen["reply"]
    seen = say(client, session_factory, voice, "हाँ")
    assert [AMLO_5, 10] in seen["expect"]["cart"] and [AMLO_AT, 10] in seen["expect"]["cart"]


# 2. Every item not added is named on its own, with its strength ------------

def test_two_items_of_one_unknown_name_are_both_named(client, catalogue, session_factory):
    voice = start(client)
    say(client, session_factory, voice, "डोलो 650 के 2 पत्ते, जायलोमैट 900 के 2 पत्ते, जायलोमैट 450 के 3 पत्ते")
    seen = say(client, session_factory, voice, "बस इतना ही।")
    missing = seen["reply"].split("आपके ऑर्डर में")[0]
    assert "जायलोमैट 900" in missing and "जायलोमैट 450" in missing


# 3. A count answer is never a new medicine ---------------------------------

def test_count_with_add_words_answers_the_bottle_question(client, catalogue, session_factory):
    voice = start(client)
    asked = say(client, session_factory, voice, "थायरोनॉर्म 112 mg के 5 पत्ते।")
    assert "बोतल में आती है" in asked["reply"]
    say(client, session_factory, voice, "5 बोतल ऐड कर दो।")
    assert lines(session_factory, voice) == [[THYRONORM_112, 5, "BOTTLE"]]


def test_boxes_with_de_do_answers_the_box_question(client, catalogue, session_factory):
    voice = start(client)
    say(client, session_factory, voice, "आर्चिटोल नैनो शुगर फ्री")
    say(client, session_factory, voice, "हाँ")
    say(client, session_factory, voice, "5 डिब्बे दे दो")
    assert lines(session_factory, voice) == [[ARACHITOL_NANO, 5, "BOX"]]


def test_number_word_with_kar_do_answers_the_count_question(client, catalogue, session_factory):
    voice = start(client)
    asked = say(client, session_factory, voice, "थायरोनॉर्म 112 mg")
    assert "बोतल" in asked["reply"]
    say(client, session_factory, voice, "पांच कर दो")
    assert lines(session_factory, voice) == [[THYRONORM_112, 5, "BOTTLE"]]


# 4. A variant word in the guess keeps that variant -------------------------

def test_gold_in_a_guessed_name_offers_only_the_gold_variant(client, catalogue, session_factory):
    # On the call "अटोरवा।" ended one turn and "कोरबा गोल्ड 20 के 5 पत्ते"
    # began the next; joined, it was offered as ATORVA 20.
    voice = start(client)
    seen = say(client, session_factory, voice, "अटोरवा कोरबा गोल्ड 20 के 5 पत्ते")
    assert seen["expect"]["question_options"] == [ATORVA_GOLD_20]


def test_gold_and_strength_answer_the_open_choice(client, catalogue, session_factory):
    voice = start(client)
    say(client, session_factory, voice, "अटोरवा गोल्ड 10 के 5 पत्ते, अटोरवा।")
    seen = say(client, session_factory, voice, "कोरबा गोल्ड 20 के 5 पत्ते")
    assert [ATORVA_GOLD_20, 5] in seen["expect"]["cart"]
    assert ATORVA_20 not in [c[0] for c in seen["expect"]["cart"]]


# Sarvam's spellings of ATORFIT and AMLODAC on this call ----------------------

def test_misheard_atorfit_is_added_directly(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "आट्रोफेड 10 के 5 पत्ते")
    assert seen["expect"]["cart"] == [[ATORFIT_10, 5]]


def test_misheard_amlodac_is_added_directly(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "एमलोडोक 5 के 5 पत्ते")
    assert seen["expect"]["cart"] == [[AMLO_5, 5]]
