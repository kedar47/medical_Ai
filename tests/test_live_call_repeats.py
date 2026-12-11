"""Live call 2026-12-09 (AMLODAC / APDROP / ATORFIT / ARACHITOL / CETIRIZINE)."""
from sqlalchemy import func, select

from app.database.models import Order
from tests.test_client_demo import cart, client_catalogue, say, session  # noqa: F401


# Direct add and batch: clear items are added at once, with one acknowledgement.

def test_clear_misheard_names_with_strength_and_count_are_added_directly(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "मुझे एम्लोडेक 10 के 5 पत्ते, एम्लोडेक 5 के 5 पत्ते।")
    assert "हाँ या नहीं" not in r["assistant_text"]
    assert len(cart(r)) == 2 and all(q == 5 and u == "STRIP" for _, q, u in cart(r))


def test_batch_of_one_brand_at_three_strengths_is_one_acknowledgement(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "आर्ट्रोफेट 10 के 5 पत्ते, आर्ट्रोफेट 20 के 5 पत्ते, आर्ट्रोफेट 5 के 5 पत्ते।")
    text = r["assistant_text"]
    assert all(f"ATORFIT {s} की 5 स्ट्रिप जोड़ दी" in text for s in (10, 20, 5))
    assert "हाँ या नहीं" not in text and "नहीं मिली" not in text
    assert len(cart(r)) == 3


def test_restated_medicine_sets_the_count_instead_of_adding(client, client_catalogue):
    voice = session(client)
    say(client, voice, "एम्लोडेक 10 के 4 पत्ते")
    r = say(client, voice, "एम्लोडेक 10 के 5 पत्ते")
    assert [q for _, q, _ in cart(r)] == [5]
    r = say(client, voice, "एम्लोडेक 10 के 2 पत्ते और")
    assert [q for _, q, _ in cart(r)] == [7]  # "और": add more


# Ambiguous: asked, never added or substituted.

def test_unsure_name_is_asked_not_added(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "लेट्रोजन के 10 पत्ते ऐड कर दें।")
    assert "CETIRIZINE TAB की 10 स्ट्रिप चाहिए" in r["assistant_text"] and cart(r) == []


def test_brand_without_strength_lists_its_variants(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "एम्लोडेक के 5 पत्ते")
    # Client call 2026-12-10: all six lines are read out, not the first three.
    assert "AMLODAC में कौन सी चाहिए: 10, 5, AT, CH, D या M 50" in r["assistant_text"] and cart(r) == []


def test_pack_that_does_not_fit_is_asked(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "आर्चिटॉल नैनो शुगर 5 बोतल ऐड कर दो।")  # it comes in boxes
    assert "ARACHITOL NANO SUGAR FREE" in r["assistant_text"] and cart(r) == []


# Pending questions: numbered picks, new counts, new medicines.

def test_numbered_option_reply_picks_it_with_the_spoken_count(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "एपी ड्रॉप 5 डब्बे जोड़ दो।")
    if "1) APDROP DM" not in r["assistant_text"]:
        r = say(client, voice, "हाँ")
    assert "1) APDROP DM" in r["assistant_text"]
    r = say(client, voice, "1")
    assert cart(r) == [("MED-00063", 5, "BOX")]  # "डब्बे" is a box; "1" is the first option


def test_number_that_is_a_strength_is_not_an_option_pick():
    from app.schemas.matching import MedicineMatchCandidate
    from app.services.voice.types import VoicePendingState
    from app.services.voice_service import VoiceService
    options = [MedicineMatchCandidate(medicine_id=f"M{i}", medicine_name=f"ATORFIT {s}", description="TAB",
                                      match_type="FUZZY_SUGGESTION") for i, s in enumerate((5, 10, 20))]
    pending = VoicePendingState(kind="candidate", candidates=options, match_status="NOT_FOUND")
    assert VoiceService._numbered_pick("5", pending) is None
    assert VoiceService._numbered_pick("नंबर 2", pending).medicine_id == "M1"


def test_no_with_new_count_changes_the_offered_count(client, client_catalogue):
    voice = session(client)
    say(client, voice, "लेट्रोजन के 10 पत्ते ऐड कर दें।")
    r = say(client, voice, "नहीं, 5 स्ट्रिप कर लीजिए।")
    assert "CETIRIZINE TAB की 5 स्ट्रिप चाहिए" in r["assistant_text"] and cart(r) == []
    r = say(client, voice, "हाँ")
    assert cart(r) == [("MED-00029", 5, "STRIP")]


def test_new_medicine_said_during_a_question_is_not_dropped(client, client_catalogue):
    voice = session(client)
    say(client, voice, "लेट्रोजन के 10 पत्ते ऐड कर दें।")
    r = say(client, voice, "आर्चिटॉल नैनो शुगर 5 बोतल ऐड कर दो।")
    assert "ARACHITOL NANO SUGAR FREE" in r["assistant_text"]


def test_padded_csv_cells_are_trimmed_on_import(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "सेराटॉप क्रीम 100 जीएम के 5 डब्बे")
    assert "CERATOP" in r["assistant_text"] and "  " not in r["assistant_text"]


# Final confirmation: one read-back, explicit yes, saved once.

def test_read_back_then_yes_saves_the_order_exactly_once(client, client_catalogue, db_session):
    voice = session(client)
    say(client, voice, "आर्ट्रोफेट 10 के 5 पत्ते, आर्ट्रोफेट 20 के 5 पत्ते")
    r = say(client, voice, "हाँ")  # "और कोई दवा, या कन्फर्म करूँ?" -> read-back
    assert "ATORFIT 10 - 5 स्ट्रिप" in r["assistant_text"] and "ATORFIT 20 - 5 स्ट्रिप" in r["assistant_text"]
    say(client, voice, "पता नहीं")  # not a yes: nothing is saved
    assert db_session.scalar(select(func.count()).select_from(Order)) == 0
    r = say(client, voice, "हाँ")
    if "कन्फर्म हो गया" not in r["assistant_text"]:
        say(client, voice, "हाँ")
    assert db_session.scalar(select(func.count()).select_from(Order)) == 1
    say(client, voice, "हाँ")  # a second yes does not save again
    assert db_session.scalar(select(func.count()).select_from(Order)) == 1


# Second live call 2026-12-09: catalogue medicines missed, summary read twice.

def test_atorva_40_with_strength_spoken_apart_is_found(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "एटोर्वा 40 के 5 पत्ते")  # catalogue name "ATORVA-40"
    assert cart(r) == [("MED-00041", 5, "STRIP")]


def test_apdrop_eye_drop_is_not_swapped_for_another_drop(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "ए पी ड्रॉप आई ड्रॉप 5 एम एल के 5 डब्बे")
    assert "APDROP EYE DROPS 5ML" in r["assistant_text"] and "APDROP DM" not in r["assistant_text"]


def test_amlodac_at_letters_are_not_read_as_eighty(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "एमलोडेक्स एटी के 5 पत्ते")
    assert "AMLODAC AT" in r["assistant_text"] and "साफ़ सुनाई नहीं" not in r["assistant_text"]
    # Client call 2026-12-10: the brand and its letters name one line, so it is
    # added (and read back before confirming) instead of a question loop.
    assert cart(r) == [("MED-00032", 5, "STRIP")]


def test_anafortan_syrup_keeps_its_form(client, client_catalogue):
    voice = session(client)
    r = say(client, voice, "एनाफर्टन सिरप 30 एम एल की 4 बोतल")
    assert "ANAFORTAN SYRUP 30ML की 4 बोतल" in r["assistant_text"] and "TAB" not in r["assistant_text"]


def test_open_question_survives_a_new_list(client, client_catalogue):
    voice = session(client)
    say(client, voice, "एटोर्वा गोल्ड 10 के 5 पत्ते, एटोर्वा गोल्ड 20 के 5 पत्ते, एटोर्वा गोल्ड 40 के 5 पत्ते, "
                       "एटोर्वा 40 के 5 पत्ते।")
    say(client, voice, "ब्रोफिन 200 के 5 पत्ते, ब्रोफिन 400 के 5 पत्ते, ब्रोफिन 600 के 5 पत्ते।")
    r = say(client, voice, "हाँ")
    assert len(cart(r)) == 7  # ATORVA 40, ATORVA GOLD 10/20/40, BRUFEN 200/400/600
    assert "नहीं जुड़ीं" not in r["assistant_text"]


def test_tentative_confirm_after_read_back_is_one_short_question(client, client_catalogue, db_session):
    voice = session(client)
    say(client, voice, "एटोर्वा 40 के 5 पत्ते")
    r = say(client, voice, "हाँ")
    assert "आपके ऑर्डर में" in r["assistant_text"]
    r = say(client, voice, "ऑर्डर कन्फर्म कर दूँ।")
    assert r["assistant_text"] == "क्या ऑर्डर कन्फर्म कर दूँ? हाँ या नहीं बोलें।"
    assert db_session.scalar(select(func.count()).select_from(Order)) == 0
    r = say(client, voice, "हाँ")
    assert "कन्फर्म हो गया" in r["assistant_text"]
    assert db_session.scalar(select(func.count()).select_from(Order)) == 1


def test_unclear_reply_after_read_back_is_not_medicine_not_found(client, client_catalogue):
    voice = session(client)
    say(client, voice, "एटोर्वा 40 के 5 पत्ते")
    say(client, voice, "हाँ")
    r = say(client, voice, "हम्म")
    assert r["assistant_text"] == "क्या ऑर्डर कन्फर्म कर दूँ? हाँ या नहीं बोलें।"


def test_change_after_read_back_needs_a_new_read_back(client, client_catalogue, db_session):
    voice = session(client)
    say(client, voice, "एटोर्वा 40 के 5 पत्ते")
    say(client, voice, "हाँ")
    say(client, voice, "ब्रूफेन 400 के 2 पत्ते")
    r = say(client, voice, "हाँ")
    assert "BRUFEN 400MG - 2 स्ट्रिप" in r["assistant_text"]  # read again, nothing saved yet
    assert db_session.scalar(select(func.count()).select_from(Order)) == 0
    say(client, voice, "हाँ")
    assert db_session.scalar(select(func.count()).select_from(Order)) == 1
