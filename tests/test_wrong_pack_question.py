"""A unit the product is not sold in is corrected, never changed silently.

The agent names the right pack, keeps nothing of the caller's count and asks
it again in that pack (pack_rules.allowed_units).
"""
from app.services.import_service import import_medicines_from_csv
from tests.test_client_demo import cart, client_catalogue, say, session  # noqa: F401

DOLO_650, CALPOL_SYP = "MED-00025", "MED-900001"


def start(client):
    voice = session(client)
    say(client, voice, "मेरा नाम टेस्ट है।")
    return voice


def test_tablet_in_boxes_is_asked_in_strips(client, client_catalogue):
    voice = start(client)
    asked = say(client, voice, "डोलो 650 के 5 डब्बे")
    assert asked["assistant_text"] == "DOLO 650MG डिब्बे में नहीं आती, स्ट्रिप में आती है। कितनी स्ट्रिप चाहिए?"
    assert cart(asked) == []
    added = say(client, voice, "5")
    assert cart(added) == [(DOLO_650, 5, "STRIP")]


def test_syrup_in_strips_is_asked_in_bottles(client, db_session, tmp_path):
    # CALPOL is not in the repo's catalogue files: one syrup row for this test.
    csv = tmp_path / "calpol.csv"
    csv.write_text("medicine_id,medicine_name,description,source_serial_number,source_row\n"
                   f"{CALPOL_SYP},CALPOL,250MG SYP 60ML,1,2\n", encoding="utf-8")
    import_medicines_from_csv(db_session, csv)
    voice = start(client)
    asked = say(client, voice, "कैलपोल सिरप के 2 पत्ते")
    assert asked["assistant_text"].endswith("पत्ते में नहीं आती, बोतल में आती है। कितनी बोतल चाहिए?")
    assert "CALPOL" in asked["assistant_text"]
    assert cart(asked) == []
    added = say(client, voice, "2")
    assert cart(added) == [(CALPOL_SYP, 2, "BOTTLE")]


def test_english_wording(client, client_catalogue):
    voice = session(client, language="en")
    say(client, voice, "my name is test")
    asked = say(client, voice, "dolo 650 5 boxes")
    assert asked["assistant_text"] == "DOLO 650MG does not come in boxes, it comes in strips. How many strips?"
    assert cart(asked) == []
