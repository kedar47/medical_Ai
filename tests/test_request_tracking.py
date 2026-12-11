"""Request tracking and quantity isolation (live call 2026-12-11, 23 items).

Every medicine the caller names gets a request ID and one status (ADDED,
ASKING, WAITING, SKIPPED, UNAVAILABLE). These tests check the actual cart
and the request ledger after every turn, not only the reply: a quantity is
never borrowed from another item, a stray number is never a strength, an
eye drop is never swapped for its DM/PD variant, and nothing disappears.
"""
from app.scripts.replay_call import observe
from tests.test_catalogue_all_rows import catalogue, start  # noqa: F401

AMLO_10, CEROM = "MED-00030", "MED-00016"
ARACHITOL_NANO = "MED-00012"
APDROP, APDROP_DM, APDROP_PD = "MED-00064", "MED-00063", "MED-00065"
ATORFIT_10, ATORFIT_20 = "MED-00070", "MED-00071"
ATORVA_10, ATORVA_GOLD_10 = "MED-00039", "MED-00036"
CORFLAM_TAB, CREMAFFIN_PLUS = "MED-00007", "MED-00023"
READ_BACK = "आपके ऑर्डर में"


def say(client, session_factory, voice, text):
    seen = observe(client, session_factory, voice, text)
    assert "error" not in seen, seen
    return seen


def statuses(seen):
    """{medicine ID or offered IDs: (status, quantity, unit)}"""
    return {r[2]: (r[1], r[3], r[4]) for r in seen["requests"]}


def test_a_name_without_a_count_never_takes_the_previous_items_count(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "ए पी ड्रॉप 5 डब्बे, आर्सीटोल नैनो शुगर फ्री।")
    # "5 डब्बे" is APDROP's own count (an eye drop may come by the box);
    # ARACHITOL never takes it and is asked.
    assert seen["expect"]["cart"] == [[APDROP, 5]]
    ledger = statuses(seen)
    assert ledger[APDROP] == ("ADDED", 5, "BOX") and ledger[ARACHITOL_NANO][0] == "ASKING"
    assert len(seen["requests"]) == 2
    assert f"ARACHITOL NANO SUGAR FREE की 5" not in seen["reply"]


def test_counted_item_then_uncounted_item_asks_the_second_count(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "एम्लोडोक 10 के 3 पत्ते, सेरोम 500")
    assert seen["expect"]["cart"] == [[AMLO_10, 3]]
    assert seen["expect"]["question_options"] == [CEROM]
    assert statuses(seen)[CEROM] == ("ASKING", None, None)
    seen = say(client, session_factory, voice, "2 पत्ते")
    assert seen["expect"]["cart"] == [[CEROM, 2], [AMLO_10, 3]]
    assert statuses(seen)[CEROM] == ("ADDED", 2, "STRIP")


def test_apdrop_is_the_plain_eye_drop_never_dm_or_pd(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "ए पी ड्रॉप 5 डब्बे")
    assert seen["expect"]["cart"] == [[APDROP, 5]]
    assert statuses(seen)[APDROP] == ("ADDED", 5, "BOX")
    assert APDROP_DM not in str(seen["requests"]) and APDROP_PD not in str(seen["requests"])


def test_a_stray_number_before_the_brand_is_not_a_strength(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "590 एट्रोफिट 10, 5 पत्ते। एट्रोफिट 20, 5 पत्ते।")
    assert seen["expect"]["cart"] == [[ATORFIT_10, 5], [ATORFIT_20, 5]]
    assert "590" not in seen["reply"] and "10/590" not in seen["reply"]
    assert statuses(seen)[ATORFIT_10] == ("ADDED", 5, "STRIP")


def test_an_unlisted_strength_is_never_invented_or_swapped(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "एट्रोफिट 15 के 5 पत्ते")
    assert seen["expect"]["cart"] == []
    assert not any(r[1] == "ADDED" for r in seen["requests"])


def test_strength_dash_count_finds_the_listed_product(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "अटोरवा 10-5 पत्ते")
    assert seen["expect"]["cart"] == [[ATORVA_10, 5]]
    assert ATORVA_GOLD_10 not in str(seen["requests"])


def test_dash_with_an_unlisted_strength_adds_nothing(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "अटोरवा 15-5 पत्ते")
    assert seen["expect"]["cart"] == []


def test_a_new_medicine_while_a_count_is_asked_is_not_that_count(client, catalogue, session_factory):
    voice = start(client)
    say(client, session_factory, voice, "आर्सीटोल नैनो शुगर फ्री")
    seen = say(client, session_factory, voice, "हाँ")
    assert seen["expect"]["question_options"] == [ARACHITOL_NANO]
    seen = say(client, session_factory, voice, "फोर फ्लैम टैब 5 पत्ते।")
    # ARACHITOL is not given "5 पत्ते"; CORFLAM is offered as a question only.
    assert seen["expect"]["cart"] == []
    assert seen["expect"]["question_options"] == [CORFLAM_TAB]
    ledger = statuses(seen)
    assert ledger[ARACHITOL_NANO][0] == "WAITING" and ledger[CORFLAM_TAB][0] == "ASKING"


def test_a_name_said_during_a_yes_no_question_is_a_new_request(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "फोर फ्लैम टैब 5 पत्ते।")
    assert seen["expect"]["question_options"] == [CORFLAM_TAB] and seen["expect"]["cart"] == []
    seen = say(client, session_factory, voice, "Gramphin Plus.")
    assert seen["expect"]["question_options"] == [CREMAFFIN_PLUS]
    ledger = statuses(seen)
    assert ledger[CORFLAM_TAB][0] == "WAITING" and ledger[CREMAFFIN_PLUS][0] == "ASKING"


def test_final_audit_names_every_request_not_added(client, catalogue, session_factory, db_session):
    from app.database.models import OrderLineItem
    voice = start(client)
    say(client, session_factory, voice, "एम्लोडोक 10 के 3 पत्ते, ए पी ड्रॉप 5 डब्बे, फोर फ्लैम टैब 5 पत्ते")
    seen = say(client, session_factory, voice, "बस इतना ही।")
    assert READ_BACK in seen["reply"]
    # APDROP "5 डब्बे" is added (eye drops may come by the box); CORFLAM's
    # yes/no was never answered and is named.
    assert "CORFLAM" in seen["reply"].split(READ_BACK)[0] and "APDROP" not in seen["reply"].split(READ_BACK)[0]
    assert {r[1] for r in seen["requests"]} <= {"ADDED", "SKIPPED", "UNAVAILABLE"}
    assert len(seen["requests"]) == 3
    seen = say(client, session_factory, voice, "Confirm.")
    assert seen["expect"]["status"] == "CONFIRMED"
    assert sorted((l.medicine_id, l.quantity) for l in db_session.query(OrderLineItem)) == [(AMLO_10, 3), (APDROP, 5)]


def test_spoken_letters_join_only_into_an_exact_brand(client, catalogue, session_factory):
    from app.services.matching_service import MedicineMatchingService
    with session_factory() as db:
        matching = MedicineMatchingService(db)
        assert matching.latinize("ए पी ड्रॉप 5 डब्बे") == "apdrop 5 डब्बे"
        assert matching.latinize("अटोरवा 10") == "atorva 10"
        # One sound away from CORFLAM: written as one word for a question, never as CORFLAM.
        assert "corflam" not in matching.latinize("फोर फ्लैम टैब").lower()
        assert matching.latinize("मुझे काफी चाहिए") == "मुझे काफी चाहिए"


# Live call 2026-12-11, 12 items saved of 21 said.
ATORFIT_5, ATORVA_GOLD_20, ATORVA_20 = "MED-00072", "MED-00037", "MED-00040"
ARACHITOL_INJ, THYRO_100, THYRO_112 = "MED-00011", "MED-00052", "MED-00053"


def test_updating_one_list_item_does_not_drop_the_rest(client, catalogue, session_factory):
    voice = start(client)
    say(client, session_factory, voice, "एट्रोफिट 10 के 12 पत्ते")
    seen = say(client, session_factory, voice,
               "एट्रोफिट 10 के 5 पत्ते, एट्रोफिट 20 के 5 पत्ते, अटोरवा गोल्ड 20 के 7 पत्ते, अटोरवा 20 के 5 पत्ते")
    assert seen["expect"]["cart"] == sorted([[ATORFIT_10, 5], [ATORFIT_20, 5], [ATORVA_GOLD_20, 7], [ATORVA_20, 5]])
    assert "ATORFIT 10 अब 5 स्ट्रिप" in seen["reply"] and "नहीं मिली" not in seen["reply"]


def test_count_said_in_the_next_turn_belongs_to_the_open_medicine(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "अटोरवा 20 के 5 पत्ते, थायरोनॉर्म 100 एमजी")
    assert seen["expect"]["question_options"] == [THYRO_100]
    seen = say(client, session_factory, voice, "के 5 पत्ते, एट्रोफिट 5 के 5 पत्ते")
    assert seen["expect"]["cart"] == sorted([[ATORVA_20, 5], [THYRO_100, 5], [ATORFIT_5, 5]])
    assert "हमारी लिस्ट में नहीं मिली" not in seen["reply"]


def test_a_bottle_of_tablets_is_never_added_as_strips(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "थायरोनॉर्म 112 mg के 5 पत्ते")
    assert seen["expect"]["cart"] == [] and seen["expect"]["question_options"] == [THYRO_112]
    assert "बोतल में आती है" in seen["reply"]
    seen = say(client, session_factory, voice, "2 बोतल")
    assert statuses(seen)[THYRO_112] == ("ADDED", 2, "BOTTLE")


def test_both_offered_variants_each_get_their_own_count(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "आर्चीटोल")
    assert seen["expect"]["question_options"] == [ARACHITOL_INJ, ARACHITOL_NANO]
    seen = say(client, session_factory, voice, "दोनों चाहिए")
    assert seen["expect"]["cart"] == [] and seen["expect"]["question_options"] == [ARACHITOL_INJ]
    seen = say(client, session_factory, voice, "5")
    assert seen["expect"]["cart"] == [[ARACHITOL_INJ, 5]] and seen["expect"]["question_options"] == [ARACHITOL_NANO]
    seen = say(client, session_factory, voice, "10")
    assert seen["expect"]["cart"] == [[ARACHITOL_INJ, 5], [ARACHITOL_NANO, 10]]


def test_a_form_word_answers_the_open_variant_question(client, catalogue, session_factory):
    voice = start(client)
    say(client, session_factory, voice, "एट्रोफिट 20 के 5 पत्ते, आर्चीटोल")
    seen = say(client, session_factory, voice, "इंजेक्शन 5 बॉक्स, एट्रोफिट 5 के 5 पत्ते")
    assert seen["expect"]["cart"] == sorted([[ATORFIT_20, 5], [ARACHITOL_INJ, 5], [ATORFIT_5, 5]])
    assert "इंजेक्शन हमारी लिस्ट में नहीं मिली" not in seen["reply"]


def test_sahi_hai_after_the_read_back_asks_for_an_explicit_yes(client, catalogue, session_factory):
    voice = start(client)
    say(client, session_factory, voice, "एट्रोफिट 20 के 5 पत्ते")
    say(client, session_factory, voice, "बस इतना ही।")
    seen = say(client, session_factory, voice, "सही है।")
    assert seen["reply"] == "क्या ऑर्डर कन्फर्म कर दूँ? हाँ या नहीं बोलें।"
    assert seen["expect"]["status"] == "ACTIVE" and seen["expect"]["unresolved"] == []
    seen = say(client, session_factory, voice, "हाँ")
    assert seen["expect"]["status"] == "CONFIRMED"


# Live call 2026-12-11 09:47: Sarvam wrote AMLODAC as "एमलोडॉप" five times.
AMLO_5, AMLO_AT, AMLO_CH, ANAFORTAN_SYP, ANAFORTAN_TAB = "MED-00031", "MED-00032", "MED-00033", "MED-00009", "MED-00010"
MISHEARD_LIST = "एमलोडॉप 5 के 10 पत्ते, एमलोडॉप एटी के 10 पत्ते, एमलोडॉप सीएच के 10 पत्ते"


def test_a_misheard_brand_repeated_in_a_list_is_asked_once(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, MISHEARD_LIST)
    assert seen["reply"] == "एक बात पूछनी है: क्या आप AMLODAC बोल रहे हैं? हाँ या नहीं बोलें।"
    assert seen["expect"]["cart"] == [] and seen["expect"]["unresolved"] == []
    seen = say(client, session_factory, voice, "हाँ")
    assert seen["expect"]["cart"] == sorted([[AMLO_5, 10], [AMLO_AT, 10], [AMLO_CH, 10]])


def test_no_to_the_brand_question_adds_nothing(client, catalogue, session_factory):
    voice = start(client)
    say(client, session_factory, voice, MISHEARD_LIST)
    seen = say(client, session_factory, voice, "नहीं")
    assert seen["expect"]["cart"] == []


def test_a_listed_brand_is_never_asked_about(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "आर्ट्रोफेट 10 के 5 पत्ते, आर्ट्रोफेट 20 के 5 पत्ते")
    assert "बोल रहे हैं" not in seen["reply"]
    assert seen["expect"]["cart"] == [[ATORFIT_10, 5], [ATORFIT_20, 5]]


def test_a_count_left_over_from_the_last_turn_is_never_a_strength(client, catalogue, session_factory):
    voice = start(client)
    say(client, session_factory, voice, "एट्रोफिट 20 के 5 पत्ते, आर्चीटोल नैनो शुगर")
    seen = say(client, session_factory, voice, "5 डब्बे एट्रोफेट 10, 5 पत्ते एट्रोफेट 5, 5 पत्ते।")
    assert "10/5" not in seen["reply"]
    assert [ATORFIT_10, 5] in seen["expect"]["cart"] and [ATORFIT_5, 5] in seen["expect"]["cart"]
    # The leading "5 डब्बे" answers ARACHITOL's open count question.
    assert seen["expect"]["cart"] == sorted([[ARACHITOL_NANO, 5], [ATORFIT_10, 5], [ATORFIT_20, 5], [ATORFIT_5, 5]])


def test_adding_the_tablet_keeps_the_syrup_question(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "एनफॉर्टन सिरप 20 एमएल के 10 बोतल, एनफॉर्टन टैब 10 पत्ते")
    assert seen["expect"]["cart"] == [[ANAFORTAN_TAB, 10]]
    assert ANAFORTAN_SYP in seen["expect"]["question_options"]
