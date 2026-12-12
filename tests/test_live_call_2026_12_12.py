"""Live call 2026-12-12 (call 72): every medicine of a spoken list is taken at once.

On the call Sarvam wrote AMLODAC as "एम्ब्लोडेक", ATORVA as "अट्रोवा", its
strength as the word "बीस", and DOLO 650 as "20650"; 5 of 8 items in one
turn fell into questions. Texts below are as Sarvam wrote them.
"""
import pytest

from tests.test_request_tracking import catalogue, say, start  # noqa: F401

TURN_1 = ("20650 के 2 पत्ते, क्रोसिन के 3 पत्ते, डिस्प्रिन के 2 पत्ते, कॉम्बीस्लाम के 4 पत्ते, सेट्रीजन के 2 पत्ते, "
          "ब्रूफेन 400 के 3 पत्ते, ब्रूफेन 200 के 2 पत्ते, सोरम 500 के 4 पत्ते, क्लोमिन के 2 पत्ते, पैरासेट के 5 पत्ते, "
          "एम्लोडेक 5 के 10 पत्ते।")
TURN_2 = ("एम्ब्लोडेक 10 के 5 पत्ते, एम्ब्लोडेक एटी के 3 पत्ते, एम्ब्लोडेक सीएच के 2 पत्ते, एम्ब्लोडेक डी के 2 पत्ते, "
          "अट्रोवा 10 के 5 पत्ते, अट्रोवा बीस के 5 पत्ते, अट्रोवा गोल्ड बीस के 5 पत्ते, अट्रोफिट 10 के 5 पत्ते।")


def test_turn_2_takes_all_eight_items_at_once(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, TURN_2)
    assert seen["expect"]["cart"] == sorted([
        ["MED-00030", 5], ["MED-00032", 3], ["MED-00033", 2], ["MED-00034", 2],
        ["MED-00039", 5], ["MED-00040", 5], ["MED-00037", 5], ["MED-00070", 5]])
    assert seen["expect"]["question_options"] == []


def test_glued_dolo_strength_is_asked_not_lost(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, TURN_1)
    assert len(seen["expect"]["cart"]) == 10
    assert seen["reply"].endswith("क्या आपको DOLO 650MG की 2 स्ट्रिप चाहिए? हाँ या नहीं बोलें।")
    seen = say(client, session_factory, voice, "हाँ")
    assert ["MED-00025", 2] in seen["expect"]["cart"]


def test_near_brand_with_a_strength_it_does_not_have_is_never_added(client, catalogue, session_factory):
    voice = start(client)
    seen = say(client, session_factory, voice, "एम्ब्लोडेक 15 के 5 पत्ते")
    assert seen["expect"]["cart"] == []


@pytest.mark.parametrize("answer", ["1ला।", "पहला।"])
def test_digit_ordinal_answers_the_list(client, catalogue, session_factory, answer):
    voice = start(client)
    say(client, session_factory, voice, "अटोर्वा के 5 पत्ते")
    seen = say(client, session_factory, voice, answer)
    assert seen["expect"]["cart"] == [["MED-00036", 5]]


def test_strength_without_gold_picks_the_plain_line(client, catalogue, session_factory):
    voice = start(client)
    say(client, session_factory, voice, "अटोर्वा के 5 पत्ते")
    seen = say(client, session_factory, voice, "20 के 5 पत्ते।")
    assert seen["expect"]["cart"] == [["MED-00040", 5]]


CASES = [
 ("एम्ब्लोडेक पांच के दस पत्ते, एम्लोडैक दस के 5 पत्ते, अमलोडेक ए टी के 3 पत्ते, एम्ब्लोडेक सी एच के 2 पत्ते, एम्लोडेक डी के 2 पत्ते, अट्रोवा दस के 5 पत्ते, एटोरवा बीस के 5 पत्ते, अटोरवा गोल्ड 20 के 5 पत्ते, आट्रोफिट दस के 5 पत्ते, अट्रोफिट सी वी 10 के 2 पत्ते।",
  [("MED-00031",10),("MED-00030",5),("MED-00032",3),("MED-00033",2),("MED-00034",2),("MED-00039",5),("MED-00040",5),("MED-00037",5),("MED-00070",5),("MED-00073",2)]),
 ("डोलो 650 के दो पत्ते, क्रोसिन के तीन पत्ते, डिस्प्रिन के दो पत्ते, कॉम्बीफ्लेम के चार पत्ते, सेट्रीजन के दो पत्ते, ब्रूफेन चार सौ के तीन पत्ते, ब्रूफेन दो सौ के दो पत्ते, सेरोम पांच सौ के चार पत्ते, क्लोमिन के दो पत्ते, पैरासिट के पांच पत्ते।",
  [("MED-00025",2),("MED-00026",3),("MED-00027",2),("MED-00028",4),("MED-00029",2),("MED-00014",3),("MED-00013",2),("MED-00016",4),("MED-00003",2),("MED-00002",5)]),
 ("थायरोनोर्म 100 के 5 पत्ते, थायरोनॉर्म 12.5 के 5 पत्ते, थायरोनॉर्म 112 की 2 बोतल, थायरोनॉर्म 125 के 3 पत्ते, कोरफ्लेम टैबलेट के 2 पत्ते, कोरफ्लेम एसपी के 2 पत्ते, एनाफोर्टन टैबलेट के 3 पत्ते, कोलोस्पा के 2 पत्ते, चतुर्भुज टैबलेट के 2 पत्ते, डॉक्टर ऑर्थो कैप्सूल के 3 पत्ते।",
  [("MED-00052",5),("MED-00054",5),("MED-00053",2),("MED-00055",3),("MED-00007",2),("MED-00005",2),("MED-00010",3),("MED-00017",2),("MED-00044",2),("MED-00046",3)]),
 ("साफी 100 एमएल की 2 बोतल, साफी 200 एमएल की 3 बोतल, क्रेमाफिन मिक्स फ्रूट सिरप की 2 बोतल, क्रीमाफिन प्लस सिरप की 2 बोतल, कोरफ्लेम सिरप की एक बोतल, एनाफोर्टन सिरप की 2 बोतल, चतुर्भुज ऑयल की 2 बोतल, डॉक्टर ऑर्थो ऑयल 60 एमएल की 2 बोतल, एक्वालूब की 2 बोतल, एपी ड्रॉप की 3 बोतल।",
  [("MED-00049",2),("MED-00050",3),("MED-00022",2),("MED-00023",2),("MED-00006",1),("MED-00009",2),("MED-00043",2),("MED-00048",2),("MED-00068",2),("MED-00064",3)]),
 ("आर्सीटोल नैनो शुगर फ्री के 2 डिब्बे, आर्चिटोल इंजेक्शन के 2 डिब्बे, सेराटोप क्रीम 2 पीस, सेराटॉप फुट केयर क्रीम 1 पीस, क्लियर्ज मैक्स 2 पीस, क्रेमा एनो 2 पीस, क्रेमाफाइन फ्रेश के 3 पत्ते, डॉक्टर ऑर्थो बाम 2 पीस, ब्रूफेन 600 के 3 पत्ते, एटोरवा 40 के 2 पत्ते।",
  [("MED-00012",2),("MED-00011",2),("MED-00057",2),("MED-00058",1),("MED-00062",2),("MED-00019",2),("MED-00024",3),("MED-00045",2),("MED-00015",3),("MED-00041",2)]),
]


@pytest.mark.parametrize("n", range(len(CASES)))
def test_ten_items_as_sarvam_writes_them_are_all_added(client, catalogue, session_factory, n):
    text, want = CASES[n]
    voice = start(client)
    seen = say(client, session_factory, voice, text)
    if "बोल रहे हैं?" in seen["reply"]:
        # No item named the misheard brand clearly: one question, then the
        # whole list is taken with the answer.
        seen = say(client, session_factory, voice, "हाँ")
    assert sorted(tuple(c) for c in seen["expect"]["cart"]) == sorted(want)
