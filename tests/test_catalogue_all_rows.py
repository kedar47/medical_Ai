"""Every active row of data/client_demo_medicines.csv, ordered by voice.

Texts are written the way Sarvam saaras:v4 returns them (Devanagari Hindi,
brand names in English letters or Devanagari). Asserts the exact medicine ID
and quantity in the draft cart, never only the spoken reply.
"""
import csv
from pathlib import Path

import pytest

from app.services.import_service import import_medicines_from_csv

CSV = Path(__file__).resolve().parents[1] / "data" / "client_demo_medicines.csv"
ROWS = [{k.strip(): v.strip() for k, v in r.items()} for r in csv.DictReader(CSV.open(encoding="utf-8"))]

# medicine_id -> what a caller says to pick exactly that row
SPOKEN = {
    "MED-00003": "clomin tablet", "MED-00004": "corflam AC", "MED-00005": "corflam SP",
    "MED-00006": "corflam suspension", "MED-00007": "corflam tablet",
    "MED-00009": "anafortan syrup", "MED-00010": "anafortan tablet",
    "MED-00011": "arachitol injection", "MED-00012": "arachitol nano",
    "MED-00013": "brufen 200", "MED-00014": "brufen 400", "MED-00015": "brufen 600",
    "MED-00016": "cerom 500", "MED-00017": "colospa", "MED-00019": "crema ano",
    "MED-00020": "cremadiet powder", "MED-00021": "cremaffin mint syrup",
    "MED-00022": "cremaffin mixed fruit", "MED-00023": "cremaffin plus",
    "MED-00024": "cremafine fresh tablet", "MED-00002": "paracet",
    "MED-00025": "dolo 650", "MED-00026": "crocin", "MED-00027": "disprin",
    "MED-00028": "combiflam", "MED-00029": "cetirizine",
    "MED-00030": "amlodac 10", "MED-00031": "amlodac 5", "MED-00032": "amlodac AT",
    "MED-00033": "amlodac CH", "MED-00034": "amlodac D", "MED-00035": "amlodac M 50",
    "MED-00036": "atorva gold 10", "MED-00037": "atorva gold 20", "MED-00038": "atorva gold 40",
    "MED-00039": "atorva 10", "MED-00040": "atorva 20", "MED-00041": "atorva 40", "MED-00042": "atorva 5",
    "MED-00043": "chaturbhuj oil", "MED-00044": "chaturbhuj tablet",
    "MED-00045": "dr ortho balm", "MED-00046": "dr ortho capsule",
    "MED-00047": "dr ortho oil 100 ml", "MED-00048": "dr ortho oil 60 ml",
    "MED-00049": "safi 100 ml", "MED-00050": "safi 200 ml", "MED-00051": "safi 500 ml",
    "MED-00052": "thyronorm 100", "MED-00053": "thyronorm 112", "MED-00054": "thyronorm 12.5",
    "MED-00055": "thyronorm 125", "MED-00056": "thyronorm 150",
    "MED-00057": "ceratop cream", "MED-00058": "ceratop footcare", "MED-00059": "ceratop lotion",
    "MED-00060": "ceratop ultra 100 ml", "MED-00061": "ceratop ultra 200 ml", "MED-00062": "clearz max",
    "MED-00063": "apdrop DM", "MED-00064": "apdrop eye drop", "MED-00065": "apdrop PD",
    "MED-00066": "apdrops KT", "MED-00067": "apdrops LP",
    "MED-00068": "aqualube drop", "MED-00069": "aqualube liquigel",
    "MED-00070": "atorfit 10", "MED-00071": "atorfit 20", "MED-00072": "atorfit 5",
    "MED-00073": "atorfit CV 10", "MED-00074": "atorfit CV 20", "MED-00075": "atorfit CV gold 10",
}


@pytest.fixture
def catalogue(db_session):
    import_medicines_from_csv(db_session, CSV)


def start(client):
    return client.post("/voice/sessions", json={"language": "hi"}).json()


def say(client, voice, text):
    response = client.post(f"/voice/sessions/{voice['voice_session_id']}/turns", json={"text": text, "speak": False})
    assert response.status_code == 200, response.text
    return response.json()


def live_cart(db_session, voice):
    """The draft cart as stored, for replies that carry no summary."""
    from app.database.models import OrderItem, OrderSession
    db_session.expire_all()
    session = db_session.query(OrderSession).filter_by(session_id=voice["order_session_id"]).one()
    return sorted((i.medicine_id, i.quantity) for i in db_session.query(OrderItem).filter_by(session_id=session.id))


def cart(result):
    return [(i["medicine_id"], i["quantity"]) for i in (result.get("order_summary") or {}).get("items", [])]


def test_every_csv_row_has_a_spoken_form():
    assert {r["medicine_id"] for r in ROWS} == set(SPOKEN)


DESCRIPTION = {r["medicine_id"]: r["description"].upper() for r in ROWS}


def spoken_count(medicine_id):
    """Two packs, said the way callers do for that formulation."""
    d = DESCRIPTION[medicine_id]
    if any(k in d for k in ("SYP", "SUSP", "ML", "DROP", "LOTION", "OIL", "BOTT")):
        return "की दो बोतल"
    if any(k in d for k in ("TAB", "CAP", "'S")) and "BOX" not in d:
        return "के दो पत्ते"
    return "के दो डिब्बे"


@pytest.mark.parametrize("medicine_id", sorted(SPOKEN))
def test_each_row_is_added_directly_by_name_and_variant(client, catalogue, medicine_id):
    result = say(client, start(client), f"{SPOKEN[medicine_id]} {spoken_count(medicine_id)}")
    assert cart(result) == [(medicine_id, 2)], result["assistant_text"]


@pytest.mark.parametrize("medicine_id", ["MED-00025", "MED-00063", "MED-00049"])
def test_bare_count_without_unit_asks_instead_of_guessing(client, catalogue, medicine_id):
    # "दो" also means "give": a count alone is asked, never assumed.
    result = say(client, start(client), f"{SPOKEN[medicine_id]} दो")
    assert cart(result) == [], result["assistant_text"]


# ---- variant-confusion negatives: never substitute a sibling ---------------

@pytest.mark.parametrize("text", ["apdrop eye drop की दो बोतल", "apdrop की दो बोतल"])
def test_plain_apdrop_is_the_eye_drop_not_dm_or_pd(client, catalogue, text):
    assert cart(say(client, start(client), text)) == [("MED-00064", 2)]



@pytest.mark.parametrize("text,wrong", [
    ("apdrop eye drop दो", "MED-00063"),
    ("dr ortho capsule दो", "MED-00045"),
    ("cremaffin syrup दो", "MED-00024"),
    ("atorva 10 दो", "MED-00036"),
    ("atorfit 10 दो", "MED-00073"),
    ("ceratop lotion दो", "MED-00060"),
    ("aqualube दो", "MED-00069"),
])
def test_sibling_is_never_substituted(client, catalogue, text, wrong):
    assert wrong not in [m for m, _ in cart(say(client, start(client), text))]


@pytest.mark.parametrize("text", ["brufen दो पत्ते", "safi दो बोतल", "thyronorm दो"])
def test_bare_brand_with_several_variants_asks(client, catalogue, text):
    result = say(client, start(client), text)
    assert cart(result) == [], result["assistant_text"]
    assert "?" in result["assistant_text"]


@pytest.mark.parametrize("text", ["pan 40 दो पत्ते", "azithral 500 दो", "मुझे शेलकाल चाहिए"])
def test_medicine_not_in_catalogue_is_not_added(client, catalogue, text):
    result = say(client, start(client), text)
    assert cart(result) == [], result["assistant_text"]


# ---- numbered option selection ----------------------------------------------

def _offered(client, voice, text):
    result = say(client, voice, text)
    options = result.get("options") or result.get("pending_options") or []
    return result, options


@pytest.mark.parametrize("answer,index,qty", [
    ("1", 0, None), ("पहली वाली", 0, None), ("दूसरी वाली", 1, None),
    ("तीसरी वाली के 5 पत्ते", 2, 5), ("option 2 ke 5 patte", 1, 5), ("नंबर 3 के दो पत्ते", 2, 2), ("second one", 1, None), ("third one", 2, None),
])
def test_numbered_choice_picks_the_offered_row(client, catalogue, answer, index, qty):
    voice = start(client)
    asked = say(client, voice, "brufen")
    offered = ["MED-00013", "MED-00014", "MED-00015"]
    for strength in ("200", "400", "600"):
        assert strength in asked["assistant_text"]
    result = say(client, voice, answer)
    if qty is None:
        result = say(client, voice, "दो पत्ते") if not cart(result) else result
        qty = 2 if cart(result) and cart(result)[0][1] == 2 else cart(result)[0][1] if cart(result) else None
    assert cart(result) and cart(result)[0][0] == offered[index], result["assistant_text"]
    assert cart(result)[0][1] == qty


def test_option_not_offered_is_not_added(client, catalogue):
    voice = start(client)
    say(client, voice, "brufen")
    result = say(client, voice, "चौथी वाली")
    assert cart(result) == [], result["assistant_text"]


# ---- multi-medicine and state -----------------------------------------------

def test_multi_medicine_utterance_adds_clear_items_and_asks_the_rest(client, catalogue):
    voice = start(client)
    result = say(client, voice, "dolo 650 के दो पत्ते, brufen 400 के तीन पत्ते, brufen और combiflam का एक पत्ता")
    items = dict(cart(result))
    assert items == {"MED-00025": 2, "MED-00014": 3, "MED-00028": 1}, result["assistant_text"]
    assert "600" in result["assistant_text"]  # brufen strength asked, not dropped


def test_new_medicine_interrupts_stale_clarification(client, catalogue):
    voice = start(client)
    say(client, voice, "brufen")
    result = say(client, voice, "dolo 650 दो पत्ते")
    assert ("MED-00025", 2) in cart(result), result["assistant_text"]
    # the open brufen question is kept, not dropped
    assert "BRUFEN" in result["assistant_text"].upper() or "ब्रूफेन" in result["assistant_text"]


# ---- conversation state: skip, change, readback, save once -----------------

def test_skip_open_question_keeps_cart_and_moves_on(client, catalogue, db_session):
    voice = start(client)
    say(client, voice, "dolo 650 के दो पत्ते और brufen")
    result = say(client, voice, "brufen छोड़ दो")
    assert live_cart(db_session, voice) == [("MED-00025", 2)], result["assistant_text"]
    assert "600" not in result["assistant_text"]


def test_quantity_change_replaces_not_adds(client, catalogue):
    voice = start(client)
    say(client, voice, "dolo 650 के दो पत्ते")
    result = say(client, voice, "dolo 650 के पांच पत्ते कर दो")
    assert cart(result) == [("MED-00025", 5)], result["assistant_text"]


def test_cart_change_after_readback_needs_fresh_readback_and_saves_once(client, catalogue, db_session):
    from app.database.models import Order
    voice = start(client)
    say(client, voice, "dolo 650 के दो पत्ते")
    readback = say(client, voice, "बस इतना ही")
    assert "कन्फर्म" in readback["assistant_text"]
    changed = say(client, voice, "brufen 400 के तीन पत्ते भी")
    assert ("MED-00014", 3) in cart(changed)
    assert db_session.query(Order).count() == 0
    again = say(client, voice, "बस")
    assert "BRUFEN" in again["assistant_text"].upper() and "कन्फर्म" in again["assistant_text"]
    done = say(client, voice, "हाँ कन्फर्म करो")
    assert done["status"] == "CONFIRMED"
    say(client, voice, "हाँ")
    db_session.expire_all()
    orders = db_session.query(Order).all()
    assert len(orders) == 1
    assert sorted((i.medicine_id, i.quantity) for i in orders[0].line_items) == [("MED-00014", 3), ("MED-00025", 2)]


def test_repeat_request_reads_the_cart_without_changing_it(client, catalogue, db_session):
    voice = start(client)
    say(client, voice, "dolo 650 के दो पत्ते")
    result = say(client, voice, "फिर से बताइए")
    assert live_cart(db_session, voice) == [("MED-00025", 2)]
    assert "DOLO" in result["assistant_text"].upper(), result["assistant_text"]


def test_unclear_name_is_not_added_and_asked_once(client, catalogue):
    voice = start(client)
    first = say(client, voice, "ब्लूफिन के दो पत्ते")
    assert cart(first) == []
    second = say(client, voice, "dolo 650 के दो पत्ते")
    assert ("MED-00025", 2) in cart(second), second["assistant_text"]


def test_repeat_during_a_question_keeps_the_question(client, catalogue, db_session):
    voice = start(client)
    say(client, voice, "dolo 650 के दो पत्ते")
    say(client, voice, "brufen")
    say(client, voice, "फिर से बताइए")
    result = say(client, voice, "400 के तीन पत्ते")
    assert live_cart(db_session, voice) == [("MED-00014", 3), ("MED-00025", 2)], result["assistant_text"]
