DEFAULT_MEDICINE_ALIASES: dict[str, str] = {
    "ब्रूफेन": "BRUFEN",
    "ब्रूफें": "BRUFEN",
    "ब्रुफेन": "BRUFEN",
    "ब्रुफें": "BRUFEN",
    "बृफेन": "BRUFEN",
    "brufin": "BRUFEN",
    "brufan": "BRUFEN",
    "क्लोमिन": "CLOMIN TAB",
    "clomin": "CLOMIN TAB",
    "कोरफ्लैम": "CORFLAM",
    "एनाफोर्टन": "ANAFORTAN",
    "अराचिटोल": "ARACHITOL",
    "क्रेमाफिन": "CREMAFFIN",
    "क्रेमा फिन": "CREMAFFIN",
    "कोलोस्पा": "COLOSPA",
    "सेरोम": "CEROM 500",
    "cerom": "CEROM 500",
    "क्रेमाडाइट": "CREMADIET",
    "dolo": "DOLO 650",
    "dolo650": "DOLO 650",
    "dolo 650": "DOLO 650",
    "डोलो": "DOLO 650",
    "crocin": "CROCIN",
    "krocin": "CROCIN",
    "क्रोसिन": "CROCIN",
    "crocin 500": "CROCIN",
    # Client demo catalogue (data/client_demo_medicines.csv, 20 medicines from the
    # client's product list). Devanagari spellings: Sarvam writes Hindi speech
    # in Devanagari. English-letter variants: common misspellings.
    "ऑगमेंटिन": "AUGMENTIN", "ऑग्मेंटिन": "AUGMENTIN", "अगमेंटिन": "AUGMENTIN",
    "ओगमेंटिन": "AUGMENTIN", "augmentine": "AUGMENTIN", "agmentin": "AUGMENTIN",
    "पैंटोसिड": "PANTOCID", "पेंटोसिड": "PANTOCID", "पैंटोसाइड": "PANTOCID",
    "pantocide": "PANTOCID", "pentocid": "PANTOCID",
    "मोंटेयर": "MONTAIR", "मॉन्टेयर": "MONTAIR", "मोंटेर": "MONTAIR", "मॉन्टेर": "MONTAIR",
    "मोन्टेयर": "MONTAIR", "montaire": "MONTAIR", "monteir": "MONTAIR", "monter": "MONTAIR",
    "लिम्सी": "LIMCEE", "लिमसी": "LIMCEE", "limsee": "LIMCEE", "limsi": "LIMCEE", "limcy": "LIMCEE",
    "डाइजीन": "DIGENE TAB", "डायजीन": "DIGENE TAB", "डाइजिन": "DIGENE TAB", "डायजिन": "DIGENE TAB",
    "digene": "DIGENE TAB", "dygene": "DIGENE TAB", "dijin": "DIGENE TAB",
    "एलेग्रा": "ALLEGRA-M", "एलिग्रा": "ALLEGRA-M", "अलेग्रा": "ALLEGRA-M", "एलेग्रा एम": "ALLEGRA-M",
    "allegra": "ALLEGRA-M", "alegra": "ALLEGRA-M",
    "कैलपोल": "CALPOL", "कालपोल": "CALPOL", "केलपोल": "CALPOL", "कैल्पोल": "CALPOL", "kalpol": "CALPOL",
    "लिवोसेट": "LEVOCET", "लेवोसेट": "LEVOCET", "लीवोसेट": "LEVOCET", "levoset": "LEVOCET",
    "livocet": "LEVOCET", "livoset": "LEVOCET",
    "कॉम्बिफ्लेम": "COMBIFLAM", "कॉम्बीफ्लेम": "COMBIFLAM", "कोम्बिफ्लेम": "COMBIFLAM",
    "कंबीफ्लेम": "COMBIFLAM", "कॉम्बिफ्लैम": "COMBIFLAM", "combiflame": "COMBIFLAM", "kombiflam": "COMBIFLAM",
    "डिस्प्रिन": "DISPRIN", "डिसप्रिन": "DISPRIN", "desprin": "DISPRIN", "dispirin": "DISPRIN",
    "वैलेंटास": "VALENTAS", "वेलेंटास": "VALENTAS", "वलेंटास": "VALENTAS", "वलन्तास": "VALENTAS",
    "वैलेंटस": "VALENTAS", "valantas": "VALENTAS", "valentus": "VALENTAS",
    "नेबिस्टार": "NEBISTAR", "नेविस्टार": "NEBISTAR", "नेबीस्टार": "NEBISTAR", "नेबिस्टर": "NEBISTAR",
    "nevistar": "NEBISTAR", "nebistaar": "NEBISTAR",
    "सेरिडॉन": "SARIDON", "सैरिडॉन": "SARIDON", "सेरीडॉन": "SARIDON", "सारिडॉन": "SARIDON",
    "सेरिडोन": "SARIDON", "seridon": "SARIDON", "sariden": "SARIDON",
    "बिकोसूल्स": "BECOSULES", "बीकोसूल्स": "BECOSULES", "बेकोसूल्स": "BECOSULES",
    "बीकोस्यूल्स": "BECOSULES", "बिकोस्यूल्स": "BECOSULES", "becosule": "BECOSULES", "becosuls": "BECOSULES",
    "डोलो 650": "DOLO 650", "डोलो-650": "DOLO 650",
    # Spellings Sarvam returned for these names on 8 kHz phone audio
    # (synthetic Hindi and English voices, 2026-11-22).
    "ऑगमेटिन": "AUGMENTIN", "augmetin": "AUGMENTIN",
    "pantosif": "PANTOCID", "pantosid": "PANTOCID", "पैटोसिड": "PANTOCID", "पैंटोसिफ": "PANTOCID",
    "मोटेयर": "MONTAIR", "moteor": "MONTAIR", "montere": "MONTAIR", "monteyar": "MONTAIR",
    "नेबस्टार": "NEBISTAR", "nebstar": "NEBISTAR", "neb star": "NEBISTAR", "नेब स्टार": "NEBISTAR",
    "जाइजीन": "DIGENE TAB",
    "bicosules": "BECOSULES", "bicosule": "BECOSULES", "becosules syrup": "BECOSULES",
    "combi flame": "COMBIFLAM", "कॉम्बी फ्लेम": "COMBIFLAM", "कॉम्बीफ्लेम": "COMBIFLAM",
    "सेरूम": "CEROM 500", "सेरूम 500": "CEROM 500",
    "limsy": "LIMCEE",
    "livosite": "LEVOCET", "livo set": "LEVOCET", "livoset": "LEVOCET",
    "creamafin": "CREMAFFIN", "cramaphil": "CREMAFFIN", "क्रेमाफिन": "CREMAFFIN", "क्रीमाफिन": "CREMAFFIN",
    "corflam": "CORFLAM", "कॉरफ्लैम": "CORFLAM", "कॉरफ्लेम": "CORFLAM", "कोरफ्लेम": "CORFLAM",
    "saridon": "SARIDON", "sardon": "SARIDON",
    # Medicines from the client's own sample calls, as Sarvam wrote them.
    "वेलेंटा": "VALENTAS", "वालंटास": "VALENTAS", "वालेंटास": "VALENTAS", "valenta": "VALENTAS",
    "नेबी स्टार": "NEBISTAR", "नेबीस्टार": "NEBISTAR", "nebi star": "NEBISTAR",
    "नेबी स्टार 5": "NEBISTAR-5", "नेबीस्टार 5": "NEBISTAR-5", "नेबिस्टार 5": "NEBISTAR-5",
    "nebistar 5": "NEBISTAR-5", "nebistar five": "NEBISTAR-5",
    "नेबी स्टार एच": "NEBISTAR-H", "नेबीस्टार एच": "NEBISTAR-H", "नेबिस्टार एच": "NEBISTAR-H", "nebistar h": "NEBISTAR-H",
    "नेबी स्टार टी": "NEBISTAR-T", "नेबीस्टार टी": "NEBISTAR-T", "नेबिस्टार टी": "NEBISTAR-T", "nebistar t": "NEBISTAR-T",
    "ड्यूफालेक": "DUPHALAC", "ड्यूफालक": "DUPHALAC", "ड्यू फालक": "DUPHALAC", "ड्यूफॉलैक": "DUPHALAC",
    "ड्यूफैलेक": "DUPHALAC", "डुफालेक": "DUPHALAC", "ड्यूफाल एक": "DUPHALAC", "ड्यूफॉल": "DUPHALAC",
    "duphalac": "DUPHALAC", "dufalac": "DUPHALAC", "dupholac": "DUPHALAC", "duphalak": "DUPHALAC",
    "सेटानिल टीएम": "CETANIL-TM", "सिटानिल टीएम": "CETANIL-TM", "चिटानिल टीएम": "CETANIL-TM",
    "सेटानल टीएम": "CETANIL-TM", "सेटनिल टीएम": "CETANIL-TM", "cetanil tm": "CETANIL-TM", "setanil tm": "CETANIL-TM",
    "मैक्स्ट्रा पी": "MAXTRA-P", "मैक्सट्रा पी": "MAXTRA-P", "मैक्स्ट्रा-पी": "MAXTRA-P", "maxtra p": "MAXTRA-P",
    # "दो स्ट्रिप बुफेन 400 चाहिए" (live call 2026-11-22).
    "बुफेन": "BRUFEN", "बुफ़ेन": "BRUFEN", "bufen": "BRUFEN",
    # The client's test calls, 2026-11-22.
    "मेक्स्टापी": "MAXTRA-P", "मैक्स्टापी": "MAXTRA-P", "मैक्सटापी": "MAXTRA-P", "मेक्सट्रापी": "MAXTRA-P",
    "मैक्स्ट्रापी": "MAXTRA-P", "maxtrapi": "MAXTRA-P", "maxtra pi": "MAXTRA-P", "maxtrap": "MAXTRA-P",
    "शिरोम": "CEROM 500", "सिरोम": "CEROM 500", "शेरोम": "CEROM 500", "cirom": "CEROM 500", "sirom": "CEROM 500",
    "बीका शूल": "BECOSULES", "बीकाशूल": "BECOSULES", "बिकाशूल": "BECOSULES", "बीकोशूल": "BECOSULES",
    "बिकोसूल": "BECOSULES", "bikashul": "BECOSULES",
    "क्रीमाफिन": "CREMAFFIN", "क्रीमाफिन प्लस": "CREMAFFIN",
    "सुमो कोल्ड": "SUMO COLD", "सूमो कोल्ड": "SUMO COLD", "sumo cold": "SUMO COLD", "sumocold": "SUMO COLD",
    "टैक्सिम ओएफ": "TAXIM-OF", "टेक्सिम ओएफ": "TAXIM-OF", "टैक्सिम ओ एफ": "TAXIM-OF", "टेक्सॉन ओएफ": "TAXIM-OF",
    "taxim of": "TAXIM-OF", "texon of": "TAXIM-OF", "taxim o f": "TAXIM-OF", "texim of": "TAXIM-OF",
    # Call recording 2026-12-07: a six-medicine list said in one breath.
    "क्रीमा फिन": "CREMAFFIN", "creamofin": "CREMAFFIN", "cream of in": "CREMAFFIN",
    "दफालेग": "DUPHALAC", "डफालेक": "DUPHALAC", "duphalic": "DUPHALAC", "dufalic": "DUPHALAC",
    "डुफलक": "DUPHALAC",
    "दोलू": "DOLO 650",
    # Live call 2026-12-10: "Safi 100 ml" was written "Shasi 100 ml". Not "shashi",
    # a common first name.
    "shasi": "SAFI",
    # Client test call 2026-12-08 (Sarvam spellings, tests/test_live_call_2026_12_08.py).
    "एलेग्र्रा": "ALLEGRA-M", "एलेग्र्रा एम": "ALLEGRA-M",
    "आर्सीटॉल": "ARACHITOL", "आर्सिटॉल": "ARACHITOL", "आर्चीटोल": "ARACHITOL",
    "केलपॉल": "CALPOL", "कैलपॉल": "CALPOL",
    "बीकासूल": "BECOSULES", "बीकासूल्स": "BECOSULES",
    "ब्रोफेन": "BRUFEN",
    "सिट्रिजन": "CETIRIZINE", "सेट्रीजिन": "CETIRIZINE", "सिट्रीजिन": "CETIRIZINE",
}


# Client calls 2026-12-10: the newer catalogue lines said in Hindi script, often
# with their variant letters spelt out ("एम्लोडेक सी एच", "ए पी ड्रॉप डी एम").
# Each spelling names one catalogue line by its letters; a bare brand ("ए पी
# ड्रॉप", "एम्लोडेक") or a brand with a number is left to the matcher, which
# asks. The caller still hears the read-back and must confirm the order.
# Brand + variant letters only ever match as the whole phrase. They are kept
# out of fuzzy scoring: "एमलोडेक्स सी एच" must not make a plain "एमलोडेक्स 10"
# look like AMLODAC-CH as well.
EXACT_ONLY_ALIASES: set[str] = set()


def _spoken_variants(heads: tuple[str, ...], tails: dict[str, str]) -> dict[str, str]:
    found = {f"{head} {tail}".strip(): target for head in heads for tail, target in tails.items()}
    EXACT_ONLY_ALIASES.update(found)
    return found


_AMLODAC = ("एम्लोडेक", "एमलोडेक", "एम्लोडेक्स", "एमलोडेक्स", "एम्लोडिक", "एमलोडिक", "अमलोडेक",
            "एम्लोडैक", "एमलोडैक", "एम्लोडाक", "amlodac", "amlodec", "amlodex")
_ATORFIT = ("एटोरफिट", "एटॉरफिट", "अटोरफिट", "एटोर्फिट", "एट्रोफिट", "एटरफिट", "atorfit", "atrofit", "atorfeet")
_APDROP = ("ए पी ड्रॉप", "ए पी ड्रॉप्स", "एपी ड्रॉप", "एपी ड्रॉप्स", "एपीड्रॉप", "ए पी ड्रोप", "एपी ड्रोप",
           "ap drop", "ap drops", "apdrop", "apdrops")

DEFAULT_MEDICINE_ALIASES.update(_spoken_variants(_AMLODAC, {
    "सी एच": "AMLODAC-CH", "सीएच": "AMLODAC-CH", "पी एच": "AMLODAC-CH", "ch": "AMLODAC-CH", "c h": "AMLODAC-CH",
    "एटी": "AMLODAC-AT", "ए टी": "AMLODAC-AT", "at": "AMLODAC-AT", "a t": "AMLODAC-AT",
    "डी": "AMLODAC-D", "d": "AMLODAC-D",
    "एम 50": "AMLODAC-M 50", "एम50": "AMLODAC-M 50", "m 50": "AMLODAC-M 50", "m50": "AMLODAC-M 50",
}))
DEFAULT_MEDICINE_ALIASES.update(_spoken_variants(_ATORFIT, {
    "सी वी 20": "ATORFIT CV 20/75", "सीवी 20": "ATORFIT CV 20/75", "सी 20": "ATORFIT CV 20/75",
    "cv 20": "ATORFIT CV 20/75", "cb 20": "ATORFIT CV 20/75", "सी वी 20 75": "ATORFIT CV 20/75",
    "सीवी 20 75": "ATORFIT CV 20/75", "cv 20 75": "ATORFIT CV 20/75",
    "सी वी 10": "ATORFIT CV 10/75", "सीवी 10": "ATORFIT CV 10/75", "cv 10": "ATORFIT CV 10/75",
    "सी वी गोल्ड": "ATORFIT CV GOLD 10", "सीवी गोल्ड": "ATORFIT CV GOLD 10", "cv gold": "ATORFIT CV GOLD 10",
}))
DEFAULT_MEDICINE_ALIASES.update(_spoken_variants(_APDROP, {
    "डी एम": "APDROP DM", "डीएम": "APDROP DM", "dm": "APDROP DM", "d m": "APDROP DM",
    "पी डी": "APDROP PD", "पीडी": "APDROP PD", "pd": "APDROP PD",
    "के टी": "APDROPS KT", "केटी": "APDROPS KT", "kt": "APDROPS KT",
    "एल पी": "APDROPS LP", "एलपी": "APDROPS LP", "lp": "APDROPS LP",
}))
DEFAULT_MEDICINE_ALIASES.update({
    # Not "सफी": also a first name ("मेरा नाम सफी है").
    "साफी": "SAFI", "साफ़ी": "SAFI", "safi": "SAFI", "saafi": "SAFI",
    "सेराटॉप": "CERATOP", "सेराटोप": "CERATOP", "सिराटॉप": "CERATOP", "सेरा टॉप": "CERATOP",
    "सेराटॉप फुटकेयर": "CERATOP FOOTCARE", "सेराटॉप फुट केयर": "CERATOP FOOTCARE",
    "सेराटॉप अल्ट्रा": "CERATOP ULTRA", "सेराटोप अल्ट्रा": "CERATOP ULTRA",
    "क्लियरज मैक्स": "CLEARZ MAX", "क्लियर्ज मैक्स": "CLEARZ MAX", "क्लीयरज मैक्स": "CLEARZ MAX",
    "क्लियर्स मैक्स": "CLEARZ MAX", "क्लियरज़ मैक्स": "CLEARZ MAX", "क्लीर्ज मैक्स": "CLEARZ MAX",
    "clearz max": "CLEARZ MAX", "clears max": "CLEARZ MAX", "clear z max": "CLEARZ MAX",
    "डिस्पिरिन": "DISPRIN", "डिस्प्रीन": "DISPRIN", "डिस्पेरिन": "DISPRIN",
    "पैरासेट": "PARACET", "पेरासेट": "PARACET", "पैरा सेट": "PARACET", "पेरा सेट": "PARACET",
    "एक्वाल्यू": "AQUALUBE", "एक्वालूब": "AQUALUBE", "एक्वाल्यूब": "AQUALUBE", "एक्वा ल्यूब": "AQUALUBE",
    "अक्वाल्यू": "AQUALUBE", "एक्वालू": "AQUALUBE", "aqualube": "AQUALUBE", "aqualu": "AQUALUBE",
    "एक्वाल्यू लिक्विजेल": "AQUALUBE LIQUIGEL", "एक्वालूब लिक्विजेल": "AQUALUBE LIQUIGEL",
    "क्रीमाफिन फ्रेश": "CREMAFINE", "क्रेमाफिन फ्रेश": "CREMAFINE", "क्रिमाफिन फ्रेश": "CREMAFINE",
    "क्रीमापिन फ्रेश": "CREMAFINE", "क्रीमाफाइन फ्रेश": "CREMAFINE", "cremafine fresh": "CREMAFINE",
    "एनाफार्टन": "ANAFORTAN", "एनाफोर्टन": "ANAFORTAN",
})


# Devanagari spellings Sarvam returns for catalogue brand words (Hindi speech
# is written in Devanagari). Each maps to the Latin brand word(s); it is used
# only when that brand is in the active catalogue, and the variant must still
# be said: "एम्लोडेक" alone is AMLODAC with its variants asked, never a guess.
SPOKEN_BRAND_WORDS: dict[str, str] = {
    "एम्लोडेक": "amlodac", "एमलोडेक": "amlodac", "अमलोडेक": "amlodac", "अम्लोडेक": "amlodac",
    "एम्लोडैक": "amlodac", "एमलोडैक": "amlodac", "एम्लोडाक": "amlodac",
    "एमलोडोक": "amlodac",  # live call 2026-12-11 18:45
    "थायरोनॉर्म": "thyronorm", "थाइरोनॉर्म": "thyronorm", "थायरोनोर्म": "thyronorm",
    "थायरोनार्म": "thyronorm", "थायरो नॉर्म": "thyronorm", "थाईरोनॉर्म": "thyronorm",
    "एटोर्वा": "atorva", "अटोर्वा": "atorva", "एटोरवा": "atorva", "एटॉर्वा": "atorva",
    "एटोरफिट": "atorfit", "अटोरफिट": "atorfit", "एटॉरफिट": "atorfit", "एटोर फिट": "atorfit",
    # Sarvam, live call 2026-12-11 18:45 and earlier calls that day.
    "आट्रोफेड": "atorfit", "आट्रोफेट": "atorfit", "एट्रोफिट": "atorfit",
    "एपड्रॉप": "apdrop", "एपड्रोप": "apdrop", "ऐपड्रॉप": "apdrop", "एप ड्रॉप": "apdrop",
    "एपड्रॉप्स": "apdrops", "एपड्रोप्स": "apdrops",
    "एक्वाल्यूब": "aqualube", "एक्वालूब": "aqualube", "एक्वा ल्यूब": "aqualube", "अक्वालूब": "aqualube",
    "सेराटॉप": "ceratop", "सेराटोप": "ceratop", "सिराटॉप": "ceratop",
    "चतुर्भुज": "chaturbhuj", "चतुरभुज": "chaturbhuj",
    "डॉक्टर ऑर्थो": "dr ortho", "डॉ ऑर्थो": "dr ortho", "डॉ. ऑर्थो": "dr ortho", "डॉक्टर ओर्थो": "dr ortho",
    "क्रेमाफाइन": "cremafine", "क्रीमाफाइन": "cremafine",
    "क्रेमा एनो": "crema ano", "क्रीमा एनो": "crema ano",
    "पैरासेट": "paracet", "पेरासेट": "paracet",
    "साफी": "safi", "सफी": "safi",
    "क्लियर्ज़": "clearz", "क्लियर्ज": "clearz", "क्लीयर्ज़": "clearz",
    # variant words, only ever read as part of a product name
    "गोल्ड": "gold", "अल्ट्रा": "ultra", "फुटकेयर": "footcare", "फुट केयर": "footcare",
    "लिक्विजेल": "liquigel", "लिक्वी जेल": "liquigel", "मैक्स": "max",
}

# Spelled letters as Sarvam writes them: "एम्लोडेक एटी" is AMLODAC-AT.
LETTER_NAMES: dict[str, str] = {
    "ए": "a", "बी": "b", "सी": "c", "डी": "d", "ई": "e", "एफ": "f", "जी": "g", "एच": "h",
    "आई": "i", "जे": "j", "के": "k", "एल": "l", "एम": "m", "एन": "n", "ओ": "o", "पी": "p",
    "क्यू": "q", "आर": "r", "एस": "s", "टी": "t", "यू": "u", "वी": "v", "एक्स": "x",
    "वाई": "y", "जेड": "z", "ज़ेड": "z",
}
