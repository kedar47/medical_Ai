"""Answers to an open question read by Sarvam's chat model. Never calls Sarvam.

The model only classifies; these tests check that VoiceService acts on its
answer only when the caller's own words support it, and that every failure
leaves the turn to the rules.
"""
import pytest

from app.core.config import get_settings
from app.database.models import Medicine
from app.services import voice_service as voice_module
from app.services.voice.understanding import TurnReading, reading_from
from tests.test_catalogue_all_rows import catalogue, live_cart, say, start  # noqa: F401


class StubReader:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def read(self, question, options, text):
        self.calls.append((question, options, text))
        return self.answers.get(text)


@pytest.fixture()
def reader(monkeypatch):
    stub = StubReader({})
    monkeypatch.setattr(get_settings(), "voice_turn_reader", "sarvam")
    monkeypatch.setattr(voice_module, "build_turn_reader", lambda settings: stub)
    return stub


def med_id(db, name, description_part):
    return next(m.medicine_id for m in db.query(Medicine).filter(Medicine.is_active.is_(True))
                if m.medicine_name == name and description_part in m.description)


def brufen_question(client, db):
    voice = start(client)
    asked = say(client, voice, "ब्रूफेन चाहिए")
    assert "400" in asked["assistant_text"] and not live_cart(db, voice)
    return voice


def test_option_by_spoken_strength_with_its_own_count(client, catalogue, db_session, reader):
    voice = brufen_question(client, db_session)
    reader.answers["चार सौ वाली तीन पत्ता"] = TurnReading("PICK", 2, 3, "STRIP")
    say(client, voice, "चार सौ वाली तीन पत्ता")
    assert live_cart(db_session, voice) == [(med_id(db_session, "BRUFEN", "400"), 3)]
    assert len(reader.calls) == 1 and len(reader.calls[0][1]) == 3  # labels only, never IDs
    assert all("MED-" not in label for label in reader.calls[0][1])


def test_a_size_read_as_a_count_is_not_used(client, catalogue, db_session, reader):
    # Live probe: "पहली वाली काफी 100 हैं मेरे" came back with qty=100 (the size).
    voice = start(client)
    assert "200" in say(client, voice, "सफी सिरप चाहिए")["assistant_text"]
    reader.answers["पहली वाली काफी 100 हैं मेरे"] = TurnReading("PICK", 1, 100, None)
    say(client, voice, "पहली वाली काफी 100 हैं मेरे")
    assert all(qty != 100 for _, qty in live_cart(db_session, voice))


def test_a_pick_without_any_supporting_word_is_ignored(client, catalogue, db_session, reader):
    voice = brufen_question(client, db_session)
    reader.answers["Hoon"] = TurnReading("PICK", 1, None, None)
    say(client, voice, "Hoon")
    assert not live_cart(db_session, voice)


def test_another_medicine_named_never_asks_the_model(client, catalogue, db_session, reader):
    voice = brufen_question(client, db_session)
    say(client, voice, "थायरोनॉर्म 25 के दो पत्ते भी")
    assert reader.calls == []


def test_plain_answers_stay_with_the_rules(client, catalogue, db_session, reader):
    voice = brufen_question(client, db_session)
    say(client, voice, "दूसरी वाली के 2 पत्ते")
    assert reader.calls == []
    assert live_cart(db_session, voice) == [(med_id(db_session, "BRUFEN", "400"), 2)]


def test_skip_in_other_words(client, catalogue, db_session, reader):
    voice = brufen_question(client, db_session)
    reader.answers["रहने दो ये वाली"] = TurnReading("SKIP")
    reply = say(client, voice, "रहने दो ये वाली")
    assert "नहीं जोड़ी" in reply["assistant_text"] and not live_cart(db_session, voice)


def test_model_failure_leaves_the_turn_unchanged(client, catalogue, db_session, reader):
    voice = brufen_question(client, db_session)
    reply = say(client, voice, "वो वाली दे दो")  # stub returns None, as on a timeout
    assert len(reader.calls) == 1 and not live_cart(db_session, voice)
    assert "200" in reply["assistant_text"]


def test_reading_shape_checks():
    assert reading_from({"intent": "PICK", "option": 4}, 3) is None
    assert reading_from({"intent": "PICK", "option": True}, 3) is None
    assert reading_from({"intent": "MAYBE"}, 3) is None
    assert reading_from({"intent": "PICK", "option": 2, "qty": 500, "unit": "KG"}, 3) == TurnReading("PICK", 2)


def test_count_from_the_callers_words_when_the_model_gives_none(client, catalogue, db_session, reader):
    # Live replay: the model returned qty=null for "चार सौ वाली तीन पत्ता".
    voice = brufen_question(client, db_session)
    reader.answers["चार सौ वाली तीन पत्ता"] = TurnReading("PICK", 2, None, None)
    say(client, voice, "चार सौ वाली तीन पत्ता")
    assert live_cart(db_session, voice) == [(med_id(db_session, "BRUFEN", "400"), 3)]


def test_the_callers_unit_word_wins(client, catalogue, db_session, reader):
    # Live replay: "पांच पत्ते" with the model's unit left out became 5 boxes.
    voice = start(client)
    say(client, voice, "एमलडॉक चाहिए")
    reader.answers["वो सीएच वाली दे दो पांच पत्ते"] = TurnReading("PICK", 4, 5, None)
    reply = say(client, voice, "वो सीएच वाली दे दो पांच पत्ते")
    assert live_cart(db_session, voice) == [("MED-00033", 5)]
    assert "स्ट्रिप" in reply["assistant_text"]


def test_a_model_yes_without_a_yes_word_never_adds_a_guess(client, catalogue, db_session, reader):
    # Live replay: the model read "O." as YES to "क्या आपको SAFI 100ML चाहिए?".
    voice = start(client)
    asked = say(client, voice, "आयरनॉर्म 12.5 के 5 पत्ते जोड़ दो।")
    assert "हाँ या नहीं" in asked["assistant_text"] and not live_cart(db_session, voice)
    reader.answers["O."] = TurnReading("YES")
    say(client, voice, "O.")
    assert not live_cart(db_session, voice)
    reader.answers["जी वही दे दो"] = TurnReading("YES")
    say(client, voice, "जी वही दे दो")
    assert live_cart(db_session, voice) == [("MED-00054", 5)]
