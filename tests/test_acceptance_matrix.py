"""Phase 1 acceptance matrix: the client's calling requirements, end to end.

Each scenario is a whole call at the text level (what speech-to-text hands
the agent) against the client's own medicine list:
  caller turns -> read-back -> confirm -> the order saved in the database.

Every scenario checks the three release rules:
  1. the saved order is exactly what the caller chose (medicine, count, unit);
  2. every medicine the caller said is accounted for: added, asked about, or
     named as not added (never dropped silently);
  3. nothing is saved before the read-back and the caller's clear yes.

Recording fixtures (tests/fixtures/client_recordings_saaras_v4.json) are the
real Saaras v4 transcripts of the client's calls. The audio replay of the
same calls through the Plivo stream runs outside pytest (it needs Sarvam).
"""
import json
from pathlib import Path

import pytest

from app.database.models import Order
from test_client_demo import cart, client_catalogue, say, session  # noqa: F401

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "client_recordings_saaras_v4.json")
                      .read_text(encoding="utf-8"))["recordings"]

DOLO, CLOMIN, CEROM, DIGENE, PANTOCID = "MED-104706", "MED-00003", "MED-00016", "MED-100031", "MED-105058"
SARIDON, DISPRIN, BRUFEN400, BRUFEN200, AUGMENTIN625 = "MED-106998", "MED-107061", "MED-00014", "MED-00013", "MED-103153"
BECOSULES, COMBIFLAM, CREMAFFIN_PLUS, DUPHALAC150, DUPHALAC250 = (
    "MED-106842", "MED-107150", "MED-00023", "MED-100034", "MED-100035")
LIMCEE, TAXIM, MONTAIR10 = "MED-104906", "MED-100577", "MED-101597"
S, B = "STRIP", "BOTTLE"


def _call(client, db_session, turns, *, confirm=True):
    """Run the caller turns, then "बस" and "हाँ कन्फर्म करो"; return
    (all replies, cart at the read-back, saved order lines or None)."""
    voice = session(client)
    replies = [say(client, voice, text) for text in turns]
    readback = say(client, voice, "बस")
    replies.append(readback)
    assert db_session.query(Order).count() == 0, "saved before the read-back and a clear yes"
    at_readback = sorted(cart(readback))
    saved = None
    if confirm and at_readback:
        assert "कन्फर्म कहें" in readback["assistant_text"], readback["assistant_text"]
        replies.append(say(client, voice, "हाँ कन्फर्म करो"))
        db_session.expire_all()
        order = db_session.query(Order).one()
        saved = sorted((line.medicine_id, line.quantity, line.unit) for line in order.line_items)
    return replies, at_readback, saved


def _said(replies) -> str:
    return " ".join(reply["assistant_text"] or "" for reply in replies)


def _check(client, db_session, turns, expected, named=(), confirm=True):
    replies, at_readback, saved = _call(client, db_session, turns, confirm=confirm)
    expected = sorted(tuple(item) for item in expected)
    assert at_readback == expected, _said(replies)
    if confirm and expected:
        assert saved == expected
    for name in named:
        assert name in _said(replies), (name, _said(replies))
    return replies


# ---- M1-M4: one medicine ---------------------------------------------------
@pytest.mark.parametrize("turn", [
    "डोलो 650 के दो पत्ते",            # M1 Hindi
    "Dolo 650 ki do strip chahiye",    # M2 Hinglish (Latin letters)
    "two strips of dolo 650",          # M3 English
    "दो पत्ते डोलो 650",               # M4 count before the name
])
def test_m01_m04_one_medicine(client, client_catalogue, db_session, turn):
    _check(client, db_session, [turn], [(DOLO, 2, S)])


# ---- M5-M11: 5, 8, 12, 20 medicines in one breath --------------------------
FIVE = [(DOLO, 2, S), (BRUFEN400, 3, S), (DIGENE, 1, S), (PANTOCID, 2, S), (SARIDON, 4, S)]


@pytest.mark.parametrize("turn", [
    "डोलो 650 के दो पत्ते, ब्रूफेन 400 के तीन पत्ते, डाइजीन के एक पत्ता, पैंटोसिड के दो पत्ते, सैरिडॉन के चार पत्ते",
    "डोलो 650 के दो पत्ते ब्रूफेन 400 के तीन पत्ते डाइजीन के एक पत्ता पैंटोसिड के दो पत्ते सैरिडॉन के चार पत्ते",
    "dolo 650 2 strips, brufen 400 3 strips, digene 1 strip, pantocid 2 strips, saridon 4 strips",
    "Dolo 650 के 2 पत्ते, Brufen 400 के 3 पत्ते, Digene के 1 पत्ता, Pantocid के 2 पत्ते, Saridon के 4 पत्ते",
    "dolo 650 ke do patte, brufen 400 ke teen patte, digene ka ek patta, pantocid ke do patte aur saridon ke char patte",
])
def test_m05_m09_five_medicines_any_style(client, client_catalogue, db_session, turn):
    _check(client, db_session, [turn], FIVE)


EIGHT_TO_TWELVE = [
    ("डोलो 650", DOLO, S), ("क्लोमिन", CLOMIN, S), ("सेरोम 500", CEROM, S), ("डाइजीन", DIGENE, S),
    ("पैंटोसिड", PANTOCID, S), ("सैरिडॉन", SARIDON, S), ("डिस्प्रिन", DISPRIN, S), ("ब्रूफेन 400", BRUFEN400, S),
    ("ब्रूफेन 200", BRUFEN200, S), ("ऑगमेंटिन 625", AUGMENTIN625, S), ("बिकोसूल", BECOSULES, B),
    ("कॉम्बिफ्लेम सिरप", COMBIFLAM, B),
]
WORDS = ["एक", "दो", "तीन", "चार", "पांच"]


@pytest.mark.parametrize("n, joiner", [(8, ", "), (8, " "), (12, " और "), (12, ", ")])
def test_m10_m11_eight_and_twelve_medicines(client, client_catalogue, db_session, n, joiner):
    pack = {S: "पत्ते", B: "बोतल"}
    items = EIGHT_TO_TWELVE[:n]
    turn = joiner.join(f"{name} के {WORDS[i % 5]} {pack[unit]}" for i, (name, _, unit) in enumerate(items))
    _check(client, db_session, [turn], [(mid, i % 5 + 1, unit) for i, (_, mid, unit) in enumerate(items)])


def test_m12_twenty_medicines_with_repeats_one_line_each(client, client_catalogue, db_session):
    items = (EIGHT_TO_TWELVE * 2)[:20]
    turn = ", ".join(f"{name} के दो {'बोतल' if unit == B else 'पत्ते'}" for name, _, unit in items)
    _check(client, db_session, [turn], [(mid, 2, unit) for _, mid, unit in EIGHT_TO_TWELVE])


# ---- M13-M16: quantities ---------------------------------------------------
@pytest.mark.parametrize("turn, expected", [
    # different counts and units in one sentence
    ("डोलो 650 के चार पत्ते, बिकोसूल की दो बोतल, ब्रूफेन 400 का एक पत्ता",
     [(DOLO, 4, S), (BECOSULES, 2, B), (BRUFEN400, 1, S)]),
    # count before each name
    ("दो स्ट्रिप डोलो 650, तीन स्ट्रिप पैंटोसिड, एक बोतल बिकोसूल", [(DOLO, 2, S), (PANTOCID, 3, S), (BECOSULES, 1, B)]),
    # unit before the count; strengths are never counts
    ("डोलो 650 पत्ते दो, ऑगमेंटिन 625 पत्ते एक, बिकोसूल 100 एमएल की दो बोतल",
     [(DOLO, 2, S), (AUGMENTIN625, 1, S), (BECOSULES, 2, B)]),
    # strengths as Saaras writes them: "150 ml", Hindi hundreds
    ("ड्यूफालेक सिरप 150 ml की दो बोतल, डुफलक ढाई सौ एमएल की तीन बोतल", [(DUPHALAC150, 2, B), (DUPHALAC250, 3, B)]),
])
def test_m13_m16_quantities(client, client_catalogue, db_session, turn, expected):
    replies = _check(client, db_session, [turn], expected)
    assert "एक ही मात्रा" not in _said(replies)


# ---- M17-M22: clarifications -----------------------------------------------
def test_m17_unlisted_and_listed_mixed_all_accounted(client, client_catalogue, db_session):
    _check(client, db_session, ["डोलो 650 के दो पत्ते, क्रोसिन के तीन पत्ते, डाइजीन के एक पत्ता, सोरबिलाइन की दो बोतल"],
           [(DOLO, 2, S), (DIGENE, 1, S)], named=["क्रोसिन", "सोरबिलाइन"])


def test_m18_variant_question_mid_list_resumes(client, client_catalogue, db_session):
    _check(client, db_session, ["डोलो 650 के दो पत्ते, क्रेमाफिन की तीन बोतल, डाइजीन के एक पत्ता", "प्लस"],
           [(DOLO, 2, S), (CREMAFFIN_PLUS, 3, B), (DIGENE, 1, S)])


def test_m19_size_question_unlisted_size(client, client_catalogue, db_session):
    replies = _check(client, db_session, ["डुफालेक 200 एमएल की तीन बोतल, डोलो 650 के दो पत्ते", "250"],
                     [(DUPHALAC250, 3, B), (DOLO, 2, S)])
    assert "150ML" in replies[0]["assistant_text"] and "450ML" in replies[0]["assistant_text"]


def test_m20_chained_yes_no_for_misheard_names(client, client_catalogue, db_session):
    _check(client, db_session, ["दोनो 650 के चार पत्ते, ब्रोफेन 200 के पांच पत्ते, डाइजीन के एक पत्ता", "हाँ", "हाँ"],
           [(DOLO, 4, S), (BRUFEN200, 5, S), (DIGENE, 1, S)])


def test_m21_no_to_a_question_skips_only_that_item(client, client_catalogue, db_session):
    _check(client, db_session, ["दोनो 650 के चार पत्ते, डाइजीन के एक पत्ता", "नहीं"], [(DIGENE, 1, S)])


def test_m22_list_said_during_a_question_keeps_both(client, client_catalogue, db_session):
    replies = _check(client, db_session, ["क्रेमाफिन की दो बोतल", "डोलो 650 के दो पत्ते, डाइजीन के एक पत्ता"],
                     [(DOLO, 2, S), (DIGENE, 1, S)])
    assert "CREMAFFIN" in replies[-2]["assistant_text"] or "CREMAFFIN" in replies[-1]["assistant_text"]


def test_m23_bas_during_a_question_names_the_open_item(client, client_catalogue, db_session):
    replies = _check(client, db_session, ["डोलो 650 के दो पत्ते, क्रेमाफिन प्लस"], [(DOLO, 2, S)])
    assert "नहीं जुड़ीं" in replies[-2]["assistant_text"] and "CREMAFFIN" in replies[-2]["assistant_text"]


# ---- M24-M28: corrections --------------------------------------------------
BASE = "डोलो 650 के दो पत्ते, डाइजीन के एक पत्ता"


@pytest.mark.parametrize("change, expected", [
    ("डोलो की मात्रा तीन कर दो", [(DOLO, 3, S), (DIGENE, 1, S)]),                           # count only
    ("डोलो तीन पत्ते कर दो और डाइजीन दो पत्ते", [(DOLO, 3, S), (DIGENE, 2, S)]),             # two at once
    ("डोलो की जगह सैरिडॉन के तीन पत्ते कर दो", [(SARIDON, 3, S), (DIGENE, 1, S)]),           # replace
    ("डोलो हटा दो", [(DIGENE, 1, S)]),                                                     # remove by name
    ("सैरिडॉन हटा दो", [(DOLO, 2, S), (DIGENE, 1, S)]),                                     # not in the order
    ("डोलो 650 की दो की जगह पांच पत्ते कर दो", [(DOLO, 5, S), (DIGENE, 1, S)]),             # old -> new count
])
def test_m24_m28_corrections(client, client_catalogue, db_session, change, expected):
    _check(client, db_session, [BASE, change], expected)


@pytest.mark.parametrize("change, expected", [
    ("हाँ, डोलो की मात्रा तीन कर दो", [(DOLO, 3, S), (DIGENE, 1, S)]),
    ("हाँ पैंटोसिड के चार पत्ते भी जोड़ दो", [(DOLO, 2, S), (DIGENE, 1, S), (PANTOCID, 4, S)]),
    ("हाँ डाइजीन हटा दो", [(DOLO, 2, S)]),
])
def test_m29_changes_said_at_the_readback(client, client_catalogue, db_session, change, expected):
    voice = session(client)
    say(client, voice, BASE)
    say(client, voice, "बस")
    reply = say(client, voice, change)
    assert reply["intent"] != "confirm_order" and db_session.query(Order).count() == 0
    final = say(client, voice, "बस")  # the changed order is read back again
    assert "कन्फर्म कहें" in final["assistant_text"], final["assistant_text"]
    say(client, voice, "हाँ कन्फर्म करो")
    db_session.expire_all()
    order = db_session.query(Order).one()
    assert sorted((l.medicine_id, l.quantity, l.unit) for l in order.line_items) == sorted(expected), final


# ---- M30-M34: confirmation and persistence ---------------------------------
def test_m30_confirm_needs_the_readback_first(client, client_catalogue, db_session):
    voice = session(client)
    say(client, voice, "डोलो 650 के दो पत्ते")
    first = say(client, voice, "कन्फर्म")
    assert "कन्फर्म कहें" in first["assistant_text"] and db_session.query(Order).count() == 0


@pytest.mark.parametrize("tentative", ["कन्फर्म कर दूं।", "ऑर्डर कन्फर्म कर दूंगा"])
def test_m31_tentative_confirm_never_saves(client, client_catalogue, db_session, tentative):
    voice = session(client)
    say(client, voice, "डोलो 650 के दो पत्ते")
    say(client, voice, "बस")
    say(client, voice, tentative)
    assert db_session.query(Order).count() == 0


def test_m32_cancel_at_the_readback_saves_nothing(client, client_catalogue, db_session):
    voice = session(client)
    say(client, voice, BASE)
    say(client, voice, "बस")
    assert say(client, voice, "हाँ कैंसल कर दो")["intent"] == "cancel_order"
    assert db_session.query(Order).count() == 0


def test_m33_confirm_twice_saves_one_order(client, client_catalogue, db_session):
    voice = session(client)
    say(client, voice, BASE)
    say(client, voice, "बस")
    say(client, voice, "हाँ कन्फर्म करो")
    say(client, voice, "हाँ कन्फर्म करो")  # heard twice (echo / repeat)
    db_session.expire_all()
    assert db_session.query(Order).count() == 1


def test_m34_echoed_hint_names_are_not_an_order(client, client_catalogue, db_session):
    _check(client, db_session, ["ब्रूफेन, डोलो 650"], [], confirm=False)


# ---- R1-R5: the client's recorded calls (real Saaras v4 transcripts) -------
@pytest.mark.parametrize("recording", FIXTURES, ids=[r["id"] for r in FIXTURES])
def test_recording_fixture(client, client_catalogue, db_session, recording):
    _check(client, db_session, [recording["transcript"], *recording["answers"]],
           recording["expected"], named=recording["named"], confirm=bool(recording["expected"]))
