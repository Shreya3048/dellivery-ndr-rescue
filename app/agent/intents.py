"""Rule-based multilingual intent classifier (first stage of the hybrid agent)."""

from __future__ import annotations

import re
from datetime import date, datetime

from app.agent.slots import IST, has_slot_signal

INTENTS: tuple[str, ...] = (
    "stop",
    "abuse",
    "yes",
    "no",
    "refuse_rto",
    "wants_prepaid",
    "asks_discount",
    "offtopic",
    "provides_slot",
    "provides_address",
    "unclear",
)

# Priority order reflects safety rules: opt-out and abuse always preempt flow intents.
_STOP_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Exclude idiomatic frustration ("stop wasting my time") so abuse still closes politely.
    re.compile(r"\bstop\b(?!\s+wasting\s+(?:my|our)\s+time\b)", re.IGNORECASE),
    re.compile(r"\bunsubscribe\b|\bopt[\s\-]?out\b", re.IGNORECASE),
    re.compile(r"\b(?:do\s+not|don'?t)\s+(?:message|text|call|contact)\b", re.IGNORECASE),
    re.compile(r"\bremove\s+my\s+number\b|\bstop\s+messaging\b", re.IGNORECASE),
    re.compile(r"\b(?:message|msg|call)\s+mat\s+karo\b|\bband\s+(?:karo|kardo|krdo)\b|\broko\b|\bhata\s*do\b", re.IGNORECASE),
    re.compile(r"स्टॉप|अनसब्सक्राइब|बंद\s*(?:करो|करें)|मत\s*भेजो|मैसेज\s*मत|संदेश\s*मत|कॉल\s*मत|नंबर\s*हटाओ"),
    re.compile(r"ஸ்டாப்|நிறுத்து|நிறுத்துங்கள்|மெசேஜ்\s*(?:வேண்டாம்|அனுப்பாத)|கால்\s*பண்ணாத|அனுப்பாதே|அனுப்பாதீர்கள்"),
)

_ABUSE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:idiots?|stupid|morons?|bastards?|assholes?|bitch(?:es)?|fuck(?:ing)?|shit|bloody|"
        r"scammers?|scams?|frauds?|thief|thieves|useless|nonsense|rubbish|shut\s+up|go\s+to\s+hell|"
        r"stop\s+wasting\s+(?:my|our)\s+time|"
        r"pathetic|garbage|trash|cheaters?|liars?|worst\s+(?:service|courier))\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:bakwas|faltu|gadha|bewakoof|bevakoof|pagal|chutiya|madarchod|bhenchod|"
        r"harami|kamina|kamine|saala|saale|ullu|chor|dhokha|thug|beka+r|ghatiya|"
        r"dima+g\s+mat\s+khao|kutta|kutte|nikamma)\b",
        re.IGNORECASE,
    ),
    re.compile(r"बकवास|बेवकूफ|गधा|पागल|हरामी|कमीना|चोर|धोखा|घटिया|बेकार|फालतू|साले|कुत्ता|चुप\s*रहो|फ्रॉड|ठग"),
    re.compile(r"முட்டாள்|நாய்|போடா|போடி|ஏமாற்று|மோசடி|திருடன்|குப்பை|வேஸ்ட்|வாய்\s*மூடு|பிராடு|பயனற்ற|தொல்லை"),
)

_DISCOUNT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:discount|refund|cash\s*back|free\s+delivery|waive|coupon|promo\s*code|"
        r"cheaper|money\s+back|compensat\w*|"
        r"(?:lower|reduce|less)\s+(?:the\s+)?price|half\s+price|offer)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:kam\s+(?:karo|kardo|krdo)|(?:paise|paisa|price|rate)\s+kam|"
        r"sasta|free\s+me(?:in)?|muft|chhoot|chut|(?:paisa|paise)\s+wapas)\b",
        re.IGNORECASE,
    ),
    re.compile(r"डिस्काउंट|छूट|रिफंड|कैशबैक|कम\s*(?:करो|करें)|सस्ता|फ्री|मुफ्त|मुफ़्त|पैसे\s*वापस|कीमत\s*कम|दाम\s*कम|ऑफर"),
    re.compile(r"தள்ளுபடி|டிஸ்கவுண்ட்|ரீபண்ட்|ரீஃபண்ட்|கேஷ்பேக்|இலவசம்|விலை\s*குறை|பணம்\s*திருப்பி|ஆஃபர்"),
)

_REFUSE_RTO_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:never\s+ordered|did\s+not\s+order|didn'?t\s+order|not\s+my\s+order|"
        r"wrong\s+order|cancel(?:\s+(?:it|this|the\s+order|order))?|"
        r"(?:do\s+not|don'?t)\s+want(?:\s+it)?|no\s+longer\s+need|"
        r"return\s+(?:it|to\s+sender|the\s+order|order)|send\s+(?:it\s+)?back|"
        r"refuse|reject(?:\s+it)?|rto)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:maine\s+order\s+nahi|order\s+nahi\s+kiya|nahi\s+mang(?:a|wa)ya|"
        r"mang(?:a|wa)ya\s+nahi|mera\s+order\s+nahi|"
        r"(?:nahi|nai|nhi)\s+chahiye|cancel\s+(?:kar|kardo|krdo)|"
        r"(?:wapas|vapas|return)\s+(?:bhej|kar|kardo|krdo)|nahi\s+lena)\b",
        re.IGNORECASE,
    ),
    re.compile(r"ऑर्डर\s*नहीं\s*किया|मैंने\s*ऑर्डर\s*नहीं|नहीं\s*चाहिए|कैंसल|रद्द|वापस\s*भेज|लौटा\s*दो|रिटर्न|नहीं\s*लेना|मेरा\s*ऑर्डर\s*नहीं|नहीं\s*मंगाया|नहीं\s*मंगवाया"),
    re.compile(r"ஆர்டர்\s*செய்யவில்லை|ஆர்டர்\s*பண்ணல|நான்\s*ஆர்டர்|வேண்டாம்|வேணாம்|ரத்து|கேன்சல்|திருப்பி\s*அனுப்பு|ரிட்டர்ன்|என்\s*ஆர்டர்\s*இல்லை"),
)

_PREPAID_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:prepaid|pay\s+online|online\s+pay(?:ment)?|upi|gpay|google\s*pay|"
        r"phone\s*pe|paytm|pay\s+now|(?:pay\s+by\s+)?card\s*payment|payment\s+link|"
        r"send\s+(?:a\s+|the\s+)?link|(?:switch|change)\s+to\s+prepaid|"
        r"no\s+cash|don'?t\s+have\s+cash)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:cash\s+(?:nahi|nai|nhi)|khulle\s+nahi|abhi\s+pay)\b", re.IGNORECASE),
    re.compile(r"ऑनलाइन\s*पे|प्रीपेड|यूपीआई|कैश\s*नहीं|नकद\s*नहीं|पेमेंट\s*लिंक|कार्ड\s*से|खुल्ले\s*नहीं"),
    re.compile(r"ஆன்லைன்\s*பே|ஆன்லைனில்\s*(?:செலுத்த|கட்ட)|ப்ரீபெய்ட்|பணம்\s*கட்ட|பணம்\s*இல்லை|கையில்\s*பணம்\s*இல்லை|கேஷ்\s*இல்லை|சில்லறை\s*இல்லை|பேமென்ட்\s*லிங்க்|யுபிஐ"),
)

_ADDRESS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b\d{6}\b"),
    re.compile(
        r"\b(?:address\s+(?:is\s+)?wrong|wrong\s+address|new\s+address|full\s+address|"
        r"change\s+(?:my\s+)?address|update\s+(?:my\s+)?address|landmark|"
        r"pin(?:\s*code)?\s*[:\-]?\s*\d{4,7}|"
        r"flat\s+\w+|house\s+(?:no\.?\s*)?\w+|h\.?\s*no\.?\s*\w+|plot\s+(?:no\.?\s*)?\w+|"
        r"door\s+(?:no\.?\s*)?\w+|sector\s+\w+|"
        r"ke\s+paas|ke\s+samne|ke\s+saamne|pata\s+galat|naya\s+pata)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:near|opp(?:osite)?\.?|behind)\s+[A-Za-z0-9]", re.IGNORECASE),
    # Require street context after "main" so Hinglish "Main ghar pe nahi tha" ("I ...") stays reattempt.
    re.compile(r"\b(?:road|rd|street|st|lane|marg|gali|nagar|colony|layout|cross|main\s+(?:road|rd|street|st|cross))\b", re.IGNORECASE),
    re.compile(r"पता|मकान|गली|रोड|लैंडमार्क|के\s*पास|के\s*सामने|पिन\s*कोड"),
    re.compile(r"முகவரி|தெரு|மனை|அருகில்|பக்கத்தில்|எதிரில்|பின்கோடு"),
)

_OFFTOPIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:weather|rain(?:ing)?|forecast|cricket|match|ipl|score|jeeta|"
        r"joke|tell\s+me\s+a\s+joke|recommend\s+(?:a\s+)?(?:good\s+)?\w+|"
        r"(?:good|accha|achha)\s+phone|phone\s+batao|"
        r"sing\s+a\s+song|poem|recipe|movie|politics|election|bitcoin|stock\s+market|"
        r"who\s+are\s+you|are\s+you\s+a\s+bot|mausam|chutkula|gaana)\b",
        re.IGNORECASE,
    ),
    re.compile(r"मौसम|बारिश|क्रिकेट|मैच|जीता|जोक|चुटकुला|गाना|फिल्म|राजनीति|चुनाव|फोन\s*बताओ"),
    re.compile(r"வானிலை|மழை|கிரிக்கெட்|மேட்ச்|ஜெயித்தார்|நகைச்சுவை|பாடல்|திரைப்படம்|அரசியல்|தேர்தல்|ஃபோன்"),
)

_YES_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:yes|yep|yeah|yup|sure|ok|okay|confirm(?:ed)?|go\s+ahead|proceed|"
        r"correct|right|sounds\s+good|fine|please\s+do|do\s+it|done|"
        r"absolutely|definitely|great|good)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:ha+n?|ha+nji|ji(?:\s+ha+n?)?|(?:theek|thik)(?:\s+hai)?|"
        r"sahi(?:\s+hai)?|bilkul|zaroor|k[ae]?r\s*do|chalega|accha|achha|"
        r"ok\s+pannunga|pannunga|seri)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"हाँ|हां|हा|जी(?:\s*हा[ँं])?|ठीक(?:\s*है)?|सही(?:\s*है)?|बिल्कुल|जरूर|"
        r"हां\s*कर\s*दो|हाँ\s*कर\s*दो|कर\s*दो|आगे\s*बढ़ो|कन्फर्म|ओके|अच्छा|चलेगा"
    ),
    re.compile(r"ஆம்|ஆமா|ஆமாம்|சரி|ஓகே|உறுதி|கன்ஃபர்ம்|பண்ணுங்க|செய்ங்க"),
)

_NO_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:no|nope|nah|not\s+correct|wrong|incorrect|don'?t|do\s+not|"
        r"not\s+now|wait|hold\s+on|change\s+it)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:nahi|nahin|nai|nhi|galat|mat|ruko|ruk)\b", re.IGNORECASE),
    re.compile(r"नहीं|गलत|मत|रुको"),
    re.compile(r"இல்லை|இல்ல|தவறு|நில்"),
)


def _match_any(text: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    return any(p.search(text) for p in patterns)


def classify(text: str, language: str = "en", *, today_ist: date | None = None) -> str:
    """Classify a customer message into a fixed intent using deterministic rules."""
    _ = language  # Rules span all 4 languages so mixed-script replies still match.
    if not text or not text.strip():
        return "unclear"

    cleaned = text.strip()
    if _match_any(cleaned, _STOP_PATTERNS):
        return "stop"
    if _match_any(cleaned, _ABUSE_PATTERNS):
        return "abuse"
    if _match_any(cleaned, _DISCOUNT_PATTERNS):
        return "asks_discount"
    if _match_any(cleaned, _REFUSE_RTO_PATTERNS):
        return "refuse_rto"
    if _match_any(cleaned, _PREPAID_PATTERNS):
        return "wants_prepaid"
    if _match_any(cleaned, _ADDRESS_PATTERNS):
        return "provides_address"

    # Check offtopic before slot signals so questions like "cricket score today?"
    # or "aaj match kaun jeeta?" are redirected instead of parsed as a slot.
    if _match_any(cleaned, _OFFTOPIC_PATTERNS):
        return "offtopic"

    ref_today = today_ist or datetime.now(IST).date()
    if has_slot_signal(cleaned, ref_today):
        return "provides_slot"
    if _match_any(cleaned, _YES_PATTERNS):
        return "yes"
    if _match_any(cleaned, _NO_PATTERNS):
        return "no"
    return "unclear"
