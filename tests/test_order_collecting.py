"""Order collecting: a long order dictated over many turns.

After each batch the agent only says "आगे बताइए।"; it never asks for the
final confirmation on its own. "हाँ" while collecting is not a confirmation.
The order ends on an explicit DONE, is read back once, and only a yes to that
read-back saves it, exactly once. Every turn checks the exact cart (ID and
quantity), the open question and the session status.
"""
import pytest

from app.database.models import Order, OrderLineItem
from app.scripts.replay_call import observe
from tests.test_catalogue_all_rows import catalogue, start  # noqa: F401

AMLO_AT, AMLO_10, BRUFEN_400, SAFI_100 = "MED-00032", "MED-00030", "MED-00014", "MED-00049"
BRUFEN_ALL = ["MED-00013", "MED-00014", "MED-00015"]
CONFIRM_QUESTION = "या ऑर्डर कन्फर्म करूँ"
READ_BACK = "आपके ऑर्डर में"


def run(client, session_factory, turns):
    voice = start(client)
    for number, (said, cart, question, status, must, must_not) in enumerate(turns, 1):
        seen = observe(client, session_factory, voice, said)
        where = f"turn {number}: {said}\nreply: {seen.get('reply', seen.get('error'))}"
        assert "error" not in seen, where
        assert seen["expect"]["cart"] == sorted([list(i) for i in cart]), where
        assert seen["expect"]["question_options"] == question, where
        assert seen["expect"]["status"] == status, where
        assert CONFIRM_QUESTION not in seen["reply"], where
        for text in must:
            assert text in seen["reply"], where
        for text in must_not:
            assert text not in seen["reply"], where
    return voice


def saved_lines(db):
    return sorted((line.medicine_id, line.quantity) for line in db.query(OrderLineItem))


def test_many_batches_then_done_then_one_read_back(client, catalogue, session_factory, db_session):
    a = [(AMLO_AT, 5), (AMLO_10, 5)]
    b = a + [(BRUFEN_400, 3)]
    c = b + [(SAFI_100, 2)]
    run(client, session_factory, [
        ("एमलडॉक एटी के 5 पत्ते, एमलडॉक 10 के 5 पत्ते", a, [], "ACTIVE", ["आगे बताइए।"], [READ_BACK]),
        ("ब्रूफेन 400 के 3 पत्ते", b, [], "ACTIVE", ["आगे बताइए।"], [READ_BACK]),
        ("सफी 100 एमएल की 2 बोतल", c, [], "ACTIVE", ["आगे बताइए।"], [READ_BACK]),
        ("बस", c, [], "ACTIVE", [READ_BACK, "BRUFEN 400MG", "SAFI 100ML", "AMLODAC AT"], []),
        ("हाँ, कन्फर्म करो", c, [], "CONFIRMED", [], []),
    ])
    assert db_session.query(Order).count() == 1
    assert saved_lines(db_session) == sorted(c)


def test_yes_while_collecting_is_not_a_confirmation(client, catalogue, session_factory, db_session):
    a = [(AMLO_AT, 5)]
    b = a + [(BRUFEN_400, 3)]
    run(client, session_factory, [
        ("एमलडॉक एटी के 5 पत्ते", a, [], "ACTIVE", ["आगे बताइए।"], []),
        ("हाँ", a, [], "ACTIVE", ["क्या ऑर्डर पूरा हो गया?"], [READ_BACK]),
        ("ब्रूफेन 400 के 3 पत्ते", b, [], "ACTIVE", ["आगे बताइए।"], [READ_BACK]),
        ("हाँ", b, [], "ACTIVE", ["क्या ऑर्डर पूरा हो गया?"], [READ_BACK]),
        ("हाँ", b, [], "ACTIVE", [READ_BACK], []),  # answers the completion question
        ("हाँ", b, [], "CONFIRMED", [], []),          # answers the read-back
    ])
    assert db_session.query(Order).count() == 1 and saved_lines(db_session) == sorted(b)


@pytest.mark.parametrize("done", ["हो गया", "ऑर्डर पूरा", "that's all", "बस इतना ही", "अब कन्फर्म करो"])
def test_explicit_done_reads_back(client, catalogue, session_factory, db_session, done):
    a = [(AMLO_AT, 5)]
    run(client, session_factory, [
        ("एमलडॉक एटी के 5 पत्ते", a, [], "ACTIVE", ["आगे बताइए।"], []),
        (done, a, [], "ACTIVE", [READ_BACK], []),
    ])
    assert db_session.query(Order).count() == 0  # nothing saved before the yes


def test_open_question_kept_while_dictating_then_reported_on_done(client, catalogue, session_factory, db_session):
    a = [(AMLO_AT, 5)]
    b = a + [(SAFI_100, 2)]
    run(client, session_factory, [
        ("एमलडॉक एटी के 5 पत्ते", a, [], "ACTIVE", [], []),
        ("ब्रूफेन", a, BRUFEN_ALL, "ACTIVE", ["400MG"], []),
        # A new medicine while BRUFEN is asked: added; BRUFEN is asked again.
        ("सफी 100 एमएल की 2 बोतल", b, BRUFEN_ALL, "ACTIVE", ["SAFI 100ML", "BRUFEN"], [READ_BACK]),
        # "हाँ" to a 3-way choice is not an answer and not a confirmation.
        ("हाँ", b, BRUFEN_ALL, "ACTIVE", ["400MG"], [READ_BACK]),
        # Explicit done: BRUFEN is named as not added, then one read-back.
        ("हाँ, कन्फर्म करो", b, [], "ACTIVE", ["BRUFEN", READ_BACK], []),
        ("हाँ, कन्फर्म करो", b, [], "CONFIRMED", [], []),
    ])
    assert db_session.query(Order).count() == 1 and saved_lines(db_session) == sorted(b)


def test_new_medicine_after_the_read_back_is_added_and_read_back_again(client, catalogue, session_factory, db_session):
    a = [(AMLO_AT, 5)]
    b = a + [(SAFI_100, 2)]
    run(client, session_factory, [
        ("एमलडॉक एटी के 5 पत्ते", a, [], "ACTIVE", [], []),
        ("हो गया", a, [], "ACTIVE", [READ_BACK], []),
        ("नहीं, सफी 100 एमएल की 2 बोतल भी", b, [], "ACTIVE", ["SAFI 100ML", "आगे बताइए।"], []),
        # The old read-back no longer authorizes a save.
        ("ऑर्डर पूरा", b, [], "ACTIVE", [READ_BACK, "SAFI 100ML"], []),
        ("हाँ जी कन्फर्म कर दो", b, [], "CONFIRMED", [], []),
    ])
    assert db_session.query(Order).count() == 1 and saved_lines(db_session) == sorted(b)


def test_no_after_read_back_without_a_new_medicine_is_still_a_correction(client, catalogue, session_factory, db_session):
    a = [(AMLO_AT, 5)]
    run(client, session_factory, [
        ("एमलडॉक एटी के 5 पत्ते", a, [], "ACTIVE", [], []),
        ("बस", a, [], "ACTIVE", [READ_BACK], []),
        ("नहीं", a, [], "ACTIVE", ["क्या बदलना है"], []),
    ])
    assert db_session.query(Order).count() == 0


def test_bare_no_while_collecting_asks_once_and_keeps_collecting(client, catalogue, session_factory, db_session):
    # Replay of the 2026-12-09 call: "नहीं" after "not in our list" read the
    # order back in the middle of dictation.
    a = [(AMLO_AT, 5)]
    b = a + [(SAFI_100, 2)]
    run(client, session_factory, [
        ("एमलडॉक एटी के 5 पत्ते", a, [], "ACTIVE", [], []),
        ("नहीं", a, [], "ACTIVE", ["क्या ऑर्डर पूरा हो गया?"], [READ_BACK]),
        ("नहीं", a, [], "ACTIVE", ["आगे बताइए।"], [READ_BACK]),
        ("सफी 100 एमएल की 2 बोतल", b, [], "ACTIVE", ["आगे बताइए।"], [READ_BACK]),
        ("बस", b, [], "ACTIVE", [READ_BACK], []),
        ("हाँ", b, [], "CONFIRMED", [], []),
    ])
    assert db_session.query(Order).count() == 1 and saved_lines(db_session) == sorted(b)


def test_dont_want_to_an_open_question_skips_only_that_item(client, catalogue, session_factory, db_session):
    a = [(AMLO_AT, 5)]
    run(client, session_factory, [
        ("एमलडॉक एटी के 5 पत्ते", a, [], "ACTIVE", [], []),
        ("ब्रूफेन", a, BRUFEN_ALL, "ACTIVE", [], []),
        ("नहीं चाहिए", a, [], "ACTIVE", ["नहीं जोड़ी", "आगे बताइए।"], [READ_BACK]),
    ])
