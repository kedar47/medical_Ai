"""Replay a phone call's transcripts through the voice engine, turn by turn.

The replay runs in a throw-away in-memory SQLite database loaded with the
catalogue CSV, through the same entry point Plivo uses
(VoiceService.process_text via POST /voice/sessions/{id}/turns). It never
writes to the real database and never calls Sarvam.

Each turn prints what the caller said, the reply, the open question's offered
medicine IDs, the unresolved list and the exact cart. With --write it saves a
golden-call file (tests/golden_calls/*.json) holding what was observed, to be
reviewed by a person and then kept as a regression test.

Usage
  List recent calls (inside the API container, where the real DB is):
    docker compose exec api python -m app.scripts.replay_call --list
  Replay a stored call:
    docker compose exec api python -m app.scripts.replay_call --call-id <id>
  Replay transcripts from a file (a JSON list of strings, or a golden file):
    python -m app.scripts.replay_call --file call.json --write tests/golden_calls/name.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

CATALOGUE = Path(__file__).resolve().parents[2] / "data" / "client_demo_medicines.csv"


def stored_calls(limit: int = 20) -> list[tuple]:
    from sqlalchemy import create_engine, text

    engine = create_engine(os.environ["DATABASE_URL"], future=True)
    with engine.connect() as conn:
        return list(conn.execute(text(
            "select call_id, count(*), min(created_at) from call_turns "
            "group by call_id order by min(created_at) desc limit :n"), {"n": limit}))


def stored_transcripts(call_id: str) -> list[str]:
    from sqlalchemy import create_engine, text

    engine = create_engine(os.environ["DATABASE_URL"], future=True)
    with engine.connect() as conn:
        rows = conn.execute(text(
            "select transcript from call_turns where call_id = :c order by sequence"), {"c": call_id})
        return [r[0] for r in rows if (r[0] or "").strip()]


def load_turns(path: Path) -> tuple[list[str], dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return [str(t) for t in data], {}
    return [t["say"] for t in data["turns"]], data


def observe(client, session_factory, voice: dict, text: str) -> dict:
    """Send one turn; return the reply and the stored state after it."""
    from app.database.models import OrderItem, OrderSession, VoiceSession

    response = client.post(f"/voice/sessions/{voice['voice_session_id']}/turns",
                           json={"text": text, "speak": False})
    if response.status_code != 200:
        return {"say": text, "http_status": response.status_code, "error": response.json().get("detail")}
    reply = response.json()
    with session_factory() as db:
        state = json.loads(db.query(VoiceSession).filter_by(
            voice_session_id=voice["voice_session_id"]).one().state_json)
        order_session = db.query(OrderSession).filter_by(session_id=voice["order_session_id"]).one()
        cart = sorted([i.medicine_id, i.quantity] for i in db.query(OrderItem).filter_by(session_id=order_session.id))
    pending = state.get("pending") or {}
    options = [c["medicine_id"] for c in pending.get("candidates", [])]
    if not options and pending.get("medicine_id"):
        options = [pending["medicine_id"]]
    return {
        "say": text,
        "reply": reply["assistant_text"],
        "intent": reply.get("intent"),
        # Every medicine asked for and its status (request ledger).
        "requests": [[r["id"], r["status"], r.get("medicine_id") or ",".join(r.get("options", [])),
                      r.get("quantity"), r.get("unit")] for r in state.get("requests", [])],
        "expect": {
            "cart": cart,
            "question_options": options,
            "unresolved": state.get("unresolved", []),
            "status": reply.get("status"),
        },
    }


def replay(client, session_factory, turns: list[str]) -> list[dict]:
    voice = client.post("/voice/sessions", json={"language": "hi"}).json()
    observed = []
    for text in turns:
        step = observe(client, session_factory, voice, text)
        observed.append(step)
        if "error" in step:
            break
    return observed


def sandbox():
    """A TestClient on an in-memory database with the catalogue loaded."""
    os.environ["DATABASE_URL"] = "sqlite+pysqlite:///:memory:"
    os.environ["VOICE_STT_PROVIDER"] = "faster-whisper"
    os.environ["VOICE_ORDER_EXTRACTOR"] = "off"
    # Replays are repeatable: Sarvam's chat model is off unless --llm is given.
    os.environ.setdefault("VOICE_TURN_READER", "off")
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session, sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.database.connection import get_db
    from app.database.models import Base
    from app.main import app
    from app.services.import_service import import_medicines_from_csv

    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool, future=True)
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)
    with factory() as db:
        import_medicines_from_csv(db, CATALOGUE)

    def get_test_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = get_test_db
    return TestClient(app), factory


def print_turns(observed: list[dict]) -> None:
    for number, step in enumerate(observed, 1):
        print(f"\n{number}. CALLER: {step['say']}")
        if "error" in step:
            print(f"   ERROR {step['http_status']}: {step['error']}")
            continue
        e = step["expect"]
        print(f"   AGENT:  {step['reply']}")
        print(f"   intent={step['intent']} status={e['status']} question={e['question_options']} "
              f"unresolved={e['unresolved']}")
        print(f"   cart={e['cart']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--list", action="store_true", help="list recent stored calls")
    source.add_argument("--call-id", help="replay a call stored in call_turns")
    source.add_argument("--file", type=Path, help="JSON list of transcripts, or a golden-call file")
    parser.add_argument("--write", type=Path, help="save the observed turns as a golden-call file")
    parser.add_argument("--name", default="", help="name for the golden-call file")
    parser.add_argument("--llm", action="store_true", help="use Sarvam's chat model (live, not repeatable)")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    if args.list:
        for call_id, turns, started in stored_calls():
            print(f"{started}  {call_id}  turns={turns}")
        return 0
    if args.call_id:
        turns, meta = stored_transcripts(args.call_id), {"source": f"call_turns {args.call_id}"}
    else:
        turns, meta = load_turns(args.file)
    os.environ["VOICE_TURN_READER"] = "sarvam" if args.llm else "off"
    client, factory = sandbox()
    observed = replay(client, factory, turns)
    print_turns(observed)
    if args.write:
        golden = {
            "name": args.name or meta.get("name") or args.write.stem,
            "source": meta.get("source", ""),
            "note": "Observed by app.scripts.replay_call. Review each turn's expect before keeping it.",
            "turns": [{k: v for k, v in step.items() if k in ("say", "expect", "error")} for step in observed],
        }
        args.write.parent.mkdir(parents=True, exist_ok=True)
        args.write.write_text(json.dumps(golden, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"\nwrote {args.write}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
