"""Golden calls: whole real phone calls replayed turn by turn.

Each tests/golden_calls/*.json file holds what the caller said (Sarvam's
transcript) and, per turn, the expected state: the exact cart (medicine ID
and quantity), the open question's offered IDs, the unresolved list and the
session status, and optionally the request ledger ("requests": ID, status,
medicine ID or offered IDs, quantity, unit). Only the keys present in a turn's "expect" are checked;
"reply_contains" / "reply_not_contains" check the spoken reply.

New files come from:  python -m app.scripts.replay_call --file ... --write tests/golden_calls/x.json
(review every turn before keeping it).
"""
import json
from pathlib import Path

import pytest

from app.scripts.replay_call import observe
from tests.test_catalogue_all_rows import catalogue, start  # noqa: F401

GOLDEN = sorted((Path(__file__).parent / "golden_calls").glob("*.json"))


@pytest.mark.parametrize("path", GOLDEN, ids=[p.stem for p in GOLDEN])
def test_golden_call(client, catalogue, session_factory, path):
    golden = json.loads(path.read_text(encoding="utf-8"))
    voice = start(client)
    for number, turn in enumerate(golden["turns"], 1):
        seen = observe(client, session_factory, voice, turn["say"])
        where = f"{path.stem} turn {number}: {turn['say']}\nreply: {seen.get('reply', seen.get('error'))}"
        if "error" in turn:
            assert seen.get("error") == turn["error"], where
            continue
        assert "error" not in seen, where
        expect = turn.get("expect", {})
        for key in ("cart", "question_options", "unresolved", "status"):
            if key in expect:
                assert seen["expect"][key] == expect[key], f"{key}\n{where}"
        if "requests" in turn:
            # The request ledger: every medicine asked for, its status, the
            # exact medicine ID, its own quantity and unit.
            assert seen["requests"] == turn["requests"], f"requests\n{where}"
        for text in expect.get("reply_contains", []):
            assert text in seen["reply"], where
        for text in expect.get("reply_not_contains", []):
            assert text not in seen["reply"], where


def test_full_live_call_saves_the_whole_order_once(client, catalogue, session_factory, db_session):
    # The 11:04 call end to end: nine medicines dictated over 25 turns, one
    # read-back, one save with exactly the cart the caller heard.
    from app.database.models import Order, OrderLineItem
    golden = json.loads((Path(__file__).parent / "golden_calls" / "live_call_2026_12_10_b.json").read_text(encoding="utf-8"))
    voice = start(client)
    for turn in golden["turns"]:
        observe(client, session_factory, voice, turn["say"])
    assert db_session.query(Order).count() == 1
    assert sorted([line.medicine_id, line.quantity] for line in db_session.query(OrderLineItem)) == golden["turns"][-1]["expect"]["cart"]
