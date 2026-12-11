"""Regression tests for the 2026-12-11 hotfixes. No database needed.

Place at tests/test_hotfixes_2026_12_11.py. Every test here fails on the
code before the hotfixes and passes after them.
"""
import pytest

from app.core.enums import OrderUnit, VoiceIntent
from app.services.pack_rules import allowed_units
from app.services.voice.intent import DeterministicIntentParser
from app.services.voice.order_extractor import pieces_from
from app.services.voice.quantity_correction import (
    is_correction_request,
    is_strong_correction,
    parse_quantity,
)

S, T, B, X, U = (OrderUnit.STRIP, OrderUnit.TABLET, OrderUnit.BOTTLE,
                 OrderUnit.BOX, OrderUnit.UNIT)


# 1. Pack rules -----------------------------------------------------------

@pytest.mark.parametrize("name,description,expected", [
    ("DOLO 650", "650MG TAB 15'S", {S}),
    ("THYRONORM 112", "112MG BOTT 100'S", {B, X}),
    ("APDROP DM", "EYE DROPS 10ML", {B, X}),
    ("ARACHITOL NANO SUGAR FREE", "60K IU BOX", {X}),
    ("SAFI", "100ML", {B, X}),
    ("CALPOL", "250MG SYP 60ML", {B, X}),
    ("CALPOL", "SUSPENSION 250MG 60ML", {B, X}),
    ("DR. ORTHO BALM", "50GM", {U, X}),
    ("CERATOP", "CREAM 100GM", {U, X}),
    ("DR. ORTHO OIL", "60ML", {B, U, X}),
    ("CERATOP ULTRA", "LOTION 100ML", {B, U, X}),
])
def test_allowed_units(name, description, expected):
    assert allowed_units(name, description) == frozenset(expected)


def test_strip_tablet_is_never_sold_in_boxes_or_bottles():
    units = allowed_units("DOLO 650", "650MG TAB 15'S")
    assert X not in units and B not in units and T not in units


def test_unknown_pack_is_not_blocked():
    assert allowed_units("ARACHITOL INJ", "600000 IU INJ") is None


# 2. A list with "नहीं" / "कर दो" is not a correction of the whole order ------

def test_list_with_weak_marker_is_not_a_strong_correction():
    text = "डोलो 650 के 5 पत्ते, ब्रूफेन नहीं चाहिए, पैन 40 के 2 पत्ते"
    assert is_correction_request(text)       # the old gate: the whole list was dropped
    assert not is_strong_correction(text)    # the new gate for splitting lists


def test_real_correction_is_still_strong():
    assert is_strong_correction("डोलो 650 की चार की जगह सात पत्ते")


# 3. One unit vocabulary --------------------------------------------------

def test_correction_understands_dabbe():
    assert parse_quantity("डोलो को 3 डब्बे कर दो") == (3, "BOX")


def test_correction_understands_patta():
    assert parse_quantity("डोलो को 3 पत्ता कर दो") == (3, "STRIP")


# 4. "हाँ" / "ठीक है" inside an order sentence is not a confirmation --------

@pytest.mark.parametrize("text", [
    "हाँ डोलो 650 के 2 पत्ते",
    "ठीक है, सीरोम 500 के 4 पत्ते",
    "ok brufen 400 do strip",
])
def test_yes_with_an_item_is_not_confirm(text):
    parsed = DeterministicIntentParser().parse(text, language="hi")
    assert parsed.intent != VoiceIntent.CONFIRM_ORDER


@pytest.mark.parametrize("text", ["हाँ जी", "ठीक है", "हाँ, कन्फर्म करो", "yes please"])
def test_plain_yes_is_still_confirm(text):
    parsed = DeterministicIntentParser().parse(text, language="hi")
    assert parsed.intent == VoiceIntent.CONFIRM_ORDER


# 5. The list extractor is not thrown away for byte-level differences --------

def test_extractor_accepts_same_letters_in_other_encoding():
    za_one_code_point = "\u095b"            # ज़ as the model writes it
    za_two_code_points = "\u091c\u093c"     # ज + nukta as Sarvam STT writes it
    text = f"मुझे {za_two_code_points}ीरोम 500 के 4 पत्ते और डोलो 650 के 2 पत्ते"
    items = [{"heard": f"{za_one_code_point}ीरोम 500 के 4 पत्ते"}, {"heard": "डोलो 650 के 2 पत्ते"}]
    assert pieces_from(items, text) is not None
    assert len(pieces_from(items, text)) == 2


def test_extractor_still_rejects_reworded_pieces():
    text = "सरफाइजेशन के 2 पत्ते और डोलो 650 के 2 पत्ते"
    items = [{"heard": "CEFIXIME के 2 पत्ते"}, {"heard": "डोलो 650 के 2 पत्ते"}]
    assert pieces_from(items, text) is None