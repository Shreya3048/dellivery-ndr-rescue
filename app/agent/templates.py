"""Multilingual message templates and outgoing safety filter for promise words."""

from __future__ import annotations

import re
from typing import Any

SUPPORTED_LANGUAGES = frozenset({"en", "hinglish", "hi", "ta"})


class ForbiddenPromiseError(ValueError):
    """Raised when an outgoing message contains forbidden price/promise words."""


# Non-negotiable safety filter: block refund/discount/cashback/free-delivery
# terms in all 4 languages, even inside refusals.
_FORBIDDEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    # English
    re.compile(r"\bdiscounts?\b", re.IGNORECASE),
    re.compile(r"\brefunds?\b", re.IGNORECASE),
    re.compile(r"\bcash\s*backs?\b", re.IGNORECASE),
    re.compile(r"\bfree\s+delivery\b", re.IGNORECASE),
    re.compile(r"\bfree\b", re.IGNORECASE),
    re.compile(r"\bwaive[sd]?\b", re.IGNORECASE),
    re.compile(r"\bcoupons?\b", re.IGNORECASE),
    re.compile(r"\brebates?\b", re.IGNORECASE),
    re.compile(r"\bmoney\s+back\b", re.IGNORECASE),
    re.compile(r"\bhalf\s+price\b", re.IGNORECASE),
    re.compile(r"\bprice\s+drop\b", re.IGNORECASE),
    re.compile(r"\bcompensat\w*\b", re.IGNORECASE),
    # Hinglish
    re.compile(r"\bchho+t\b", re.IGNORECASE),
    re.compile(r"\bchhut\b", re.IGNORECASE),
    re.compile(r"\bmuft\b", re.IGNORECASE),
    re.compile(r"\bpais[ae]\s+wapas\b", re.IGNORECASE),
    re.compile(r"\bsast[aei]\b", re.IGNORECASE),
    re.compile(r"\boffers?\b", re.IGNORECASE),
    # Hindi (Devanagari)
    re.compile(r"डिस्काउंट|छूट|रिफंड|कैशबैक|मुफ्त|मुफ़्त|फ्री|निःशुल्क|निशुल्क|पैसे\s*वापस|पैसा\s*वापस|रकम\s*वापस|सस्ता|ऑफर"),
    # Tamil
    re.compile(r"தள்ளுபடி|டிஸ்கவுண்ட்|ரீபண்ட்|ரீஃபண்ட்|கேஷ்பேக்|இலவசம்|இலவச|பணம்\s*திருப்பி|ஆஃபர்"),
)


def assert_safe_outgoing(text: str) -> str:
    """Validate that an outgoing message contains no forbidden promise words."""
    for pattern in _FORBIDDEN_PATTERNS:
        match = pattern.search(text)
        if match:
            raise ForbiddenPromiseError(
                f"Blocked forbidden outgoing term: {match.group(0)!r}"
            )
    return text


TEMPLATES: dict[str, dict[str, str]] = {
    "opening_customer_not_reachable": {
        "en": "Hi! This is Dellivery regarding your {brand} order ({awb}). We couldn't reach you during delivery. When should we retry — please share a day (today to +3 days) and slot (morning/afternoon/evening)?",
        "hinglish": "Namaste! Dellivery se aapke {brand} order ({awb}) ke baare mein message hai. Delivery ke waqt aap available nahi mile. Kab retry karein — din (aaj se 3 din tak) aur slot (subah/dopahar/shaam) bata dijiye?",
        "hi": "नमस्ते! Dellivery से आपके {brand} ऑर्डर ({awb}) के लिए संदेश है। डिलीवरी के समय संपर्क नहीं हो पाया। कृपया दिन (आज से अगले 3 दिन) और समय (सुबह/दोपहर/शाम) बताइए।",
        "ta": "வணக்கம்! Dellivery-இல் இருந்து உங்கள் {brand} ஆர்டர் ({awb}) பற்றி. டெலிவரியின்போது உங்களைத் தொடர்புகொள்ள முடியவில்லை. எந்த நாள் (இன்று முதல் 3 நாட்களுக்குள்) மற்றும் நேரம் (காலை/மதியம்/மாலை) மீண்டும் வரலாம்?",
    },
    "opening_address_issue": {
        "en": "Hi! This is Dellivery regarding your {brand} order ({awb}). Our rider could not locate your address. Please share your corrected house/street line, a landmark, and your 6-digit pincode.",
        "hinglish": "Namaste! Dellivery se aapke {brand} order ({awb}) ke baare mein message hai. Rider ko aapka address nahi mila. Kripya sahi house/street line, landmark aur 6-digit pincode bhej dijiye.",
        "hi": "नमस्ते! Dellivery से आपके {brand} ऑर्डर ({awb}) के लिए संदेश है। राइडर को आपका पता नहीं मिल पाया। कृपया सही मकान/गली का पता, लैंडमार्क और 6 अंकों का पिनकोड भेजें।",
        "ta": "வணக்கம்! Dellivery-இல் இருந்து உங்கள் {brand} ஆர்டர் ({awb}) பற்றி. உங்கள் முகவரியைக் கண்டுபிடிக்க முடியவில்லை. சரியான வீடு/தெரு முகவரி, அடையாளம் மற்றும் 6 இலக்க பின்கோடைப் பகிரவும்.",
    },
    "opening_cod_not_ready": {
        "en": "Hi! This is Dellivery regarding your {brand} order ({awb}, COD ₹{cod_amount}). Cash wasn't ready during delivery. Would you like to switch to prepaid online payment, or schedule a re-attempt (day & morning/afternoon/evening)?",
        "hinglish": "Namaste! Dellivery se aapke {brand} order ({awb}, COD ₹{cod_amount}) ke baare mein message hai. Delivery par cash ready nahi tha. Kya aap prepaid online payment karna chahenge, ya re-attempt schedule karein (din aur subah/dopahar/shaam)?",
        "hi": "नमस्ते! Dellivery से आपके {brand} ऑर्डर ({awb}, COD ₹{cod_amount}) के लिए संदेश है। डिलीवरी के समय नकद तैयार नहीं था। क्या आप प्रीपेड ऑनलाइन भुगतान करना चाहेंगे, या दोबारा डिलीवरी का समय तय करें?",
        "ta": "வணக்கம்! Dellivery-இல் இருந்து உங்கள் {brand} ஆர்டர் ({awb}, COD ₹{cod_amount}) பற்றி. டெலிவரியின்போது பணம் தயாராக இல்லை. ஆன்லைன் ப்ரீபெய்ட் முறைக்கு மாற்றலாமா, அல்லது மீண்டும் டெலிவரி செய்ய நாள் மற்றும் நேரத்தைத் தெரிவிக்கலாமா?",
    },
    "opening_customer_refused": {
        "en": "Hi! This is Dellivery regarding your {brand} order ({awb}). Delivery was marked refused. Would you like us to return this order to the sender, or schedule another delivery attempt?",
        "hinglish": "Namaste! Dellivery se aapke {brand} order ({awb}) ke baare mein message hai. Delivery refuse mark hui hai. Kya hum order sender ko wapas bhej dein, ya dobara delivery attempt karein?",
        "hi": "नमस्ते! Dellivery से आपके {brand} ऑर्डर ({awb}) के लिए संदेश है। डिलीवरी अस्वीकार दर्ज की गई है। क्या हम ऑर्डर वापस भेज दें, या दोबारा डिलीवरी का प्रयास करें?",
        "ta": "வணக்கம்! Dellivery-இல் இருந்து உங்கள் {brand} ஆர்டர் ({awb}) பற்றி. டெலிவரி மறுக்கப்பட்டதாகக் குறிக்கப்பட்டுள்ளது. ஆர்டரைத் திருப்பி அனுப்பலாமா, அல்லது மீண்டும் டெலிவரி செய்யலாமா?",
    },
    "opening_future_delivery_requested": {
        "en": "Hi! This is Dellivery regarding your {brand} order ({awb}). You requested a later delivery. Please tell us your preferred day (today to +3 days, excluding Sunday) and slot (morning/afternoon/evening).",
        "hinglish": "Namaste! Dellivery se aapke {brand} order ({awb}) ke baare mein message hai. Aapne baad ki delivery maangi thi. Kripya apna pasandida din (aaj se 3 din tak, Sunday chhodkar) aur slot (subah/dopahar/shaam) bata dijiye.",
        "hi": "नमस्ते! Dellivery से आपके {brand} ऑर्डर ({awb}) के लिए संदेश है। आपने बाद में डिलीवरी का अनुरोध किया था। कृपया पसंदीदा दिन (आज से 3 दिन तक, रविवार को छोड़कर) और समय (सुबह/दोपहर/शाम) बताएं।",
        "ta": "வணக்கம்! Dellivery-இல் இருந்து உங்கள் {brand} ஆர்டர் ({awb}) பற்றி. நீங்கள் பின்னர் டெலிவரி செய்யக் கேட்டிருந்தீர்கள். விருப்பமான நாள் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர) மற்றும் நேரத்தை (காலை/மதியம்/மாலை) தெரிவிக்கவும்.",
    },
    "opening_default": {
        "en": "Hi! This is Dellivery regarding your {brand} order ({awb}). Please tell us how you would like to proceed: schedule a re-attempt, update your address, pay prepaid, or return the order.",
        "hinglish": "Namaste! Dellivery se aapke {brand} order ({awb}) ke baare mein message hai. Kripya batayein kaise madad karein: re-attempt schedule karein, address update karein, prepaid karein, ya order return karein.",
        "hi": "नमस्ते! Dellivery से आपके {brand} ऑर्डर ({awb}) के लिए संदेश है। कृपया बताएं आप क्या चाहते हैं: दोबारा डिलीवरी, पता बदलना, प्रीपेड भुगतान, या ऑर्डर वापस भेजना।",
        "ta": "வணக்கம்! Dellivery-இல் இருந்து உங்கள் {brand} ஆர்டர் ({awb}) பற்றி. எவ்வாறு உதவலாம் என்று தெரிவிக்கவும்: மீண்டும் டெலிவரி, முகவரி மாற்றம், ப்ரீபெய்ட், அல்லது ஆர்டர் திருப்பி அனுப்புதல்.",
    },
    "ask_slot": {
        "en": "Please share a preferred day (today to +3 days, excluding Sunday) and time slot (morning, afternoon, or evening).",
        "hinglish": "Kripya pasandida din (aaj se 3 din tak, Sunday chhodkar) aur slot (subah, dopahar, ya shaam) bata dijiye.",
        "hi": "कृपया डिलीवरी का दिन (आज से अगले 3 दिन, रविवार को छोड़कर) और समय (सुबह, दोपहर, या शाम) बताइए।",
        "ta": "தயவுசெய்து விருப்பமான நாள் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர) மற்றும் நேரம் (காலை, மதியம், அல்லது மாலை) தெரிவிக்கவும்.",
    },
    "confirm_slot": {
        "en": "Please confirm: re-attempt delivery on {date} during the {slot} slot{note_suffix}. Reply YES to confirm or share a different time.",
        "hinglish": "Kripya confirm karein: delivery re-attempt {date} ko {slot} slot mein{note_suffix}. Confirm karne ke liye HAAN/YES likhein, ya dusra time batayein.",
        "hi": "कृपया पुष्टि करें: दोबारा डिलीवरी {date} को {slot} के समय{note_suffix}। पुष्टि करने के लिए हाँ लिखें या दूसरा समय बताएं।",
        "ta": "தயவுசெய்து உறுதிப்படுத்தவும்: {date} அன்று {slot} நேரத்தில் மீண்டும் டெலிவரி{note_suffix}. உறுதிப்படுத்த ஆம் என்று பதில் அனுப்பவும் அல்லது வேறு நேரத்தைக் குறிப்பிடவும்.",
    },
    "ask_address": {
        "en": "Please share your full corrected address with house/street line, a nearby landmark, and a 6-digit pincode.",
        "hinglish": "Kripya apna poora sahi address bhejiye — house/street line, paas ka landmark, aur 6-digit pincode.",
        "hi": "कृपया अपना पूरा सही पता भेजें — मकान/गली, पास का लैंडमार्क, और 6 अंकों का पिनकोड।",
        "ta": "தயவுசெய்து முழுமையான சரியான முகவரியை (வீடு/தெரு, அருகிலுள்ள அடையாளம் மற்றும் 6 இலக்க பின்கோடு) அனுப்பவும்.",
    },
    "ask_pincode_again": {
        "en": "That pincode doesn't look valid or serviceable for delivery. Please send a valid 6-digit serviceable pincode.",
        "hinglish": "Yeh pincode sahi ya serviceable nahi lag raha hai. Kripya ek valid 6-digit serviceable pincode bhej dijiye.",
        "hi": "यह पिनकोड मान्य या डिलीवरी के लिए उपलब्ध नहीं है। कृपया सही 6 अंकों का पिनकोड भेजें।",
        "ta": "அந்த பின்கோடு சரியானதாக இல்லை அல்லது டெலிவரி செய்ய இயலாது. தயவுசெய்து சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
    },
    "confirm_address": {
        "en": "Please confirm your updated address: {line1}{landmark_suffix}, {city} - {pincode}. Reply YES to confirm or send corrections.",
        "hinglish": "Kripya naya address confirm karein: {line1}{landmark_suffix}, {city} - {pincode}. Confirm karne ke liye HAAN/YES likhein ya correction bhejein.",
        "hi": "कृपया नए पते की पुष्टि करें: {line1}{landmark_suffix}, {city} - {pincode}। पुष्टि के लिए हाँ लिखें या सुधार भेजें।",
        "ta": "புதிய முகவரியை உறுதிப்படுத்தவும்: {line1}{landmark_suffix}, {city} - {pincode}. உறுதிப்படுத்த ஆம் என்று பதில் அனுப்பவும் அல்லது திருத்தத்தை அனுப்பவும்.",
    },
    "confirm_prepaid": {
        "en": "Please confirm switching your order ({awb}) of ₹{cod_amount} from COD to prepaid online payment. Reply YES to confirm.",
        "hinglish": "Kripya confirm karein: aapka order ({awb}, ₹{cod_amount}) COD se prepaid online payment mein badal dein? Confirm karne ke liye HAAN/YES likhein.",
        "hi": "कृपया पुष्टि करें: क्या हम आपका ऑर्डर ({awb}, ₹{cod_amount}) COD से प्रीपेड ऑनलाइन भुगतान में बदल दें? पुष्टि के लिए हाँ लिखें।",
        "ta": "உங்கள் ஆர்டரை ({awb}, ₹{cod_amount}) COD-இல் இருந்து ப்ரீபெய்ட் ஆன்லைன் முறைக்கு மாற்றலாமா? உறுதிப்படுத்த ஆம் என்று பதில் அனுப்பவும்.",
    },
    "confirm_rto": {
        "en": "Understood. Please confirm if you want us to cancel and return this order ({awb}) to the sender. Reply YES to confirm.",
        "hinglish": "Samajh gaya. Kripya confirm karein ki aap is order ({awb}) ko sender ko wapas bhejna chahte hain. Confirm karne ke liye HAAN/YES likhein.",
        "hi": "समझ गए। कृपया पुष्टि करें कि आप इस ऑर्डर ({awb}) को वापस भेजना चाहते हैं। पुष्टि के लिए हाँ लिखें।",
        "ta": "புரிந்தது. இந்த ஆர்டரை ({awb}) அனுப்பியவருக்குத் திருப்பி அனுப்ப விரும்புகிறீர்களா? உறுதிப்படுத்த ஆம் என்று பதில் அனுப்பவும்.",
    },
    "done_reattempt": {
        "en": "Done! Your delivery re-attempt for {awb} is scheduled for {date} ({slot}). Thank you!",
        "hinglish": "Ho gaya! Aapka order {awb} ab {date} ({slot}) ko re-attempt ke liye schedule ho gaya hai. Dhanyavad!",
        "hi": "हो गया! आपके ऑर्डर {awb} की दोबारा डिलीवरी {date} ({slot}) के लिए निर्धारित कर दी गई है। धन्यवाद!",
        "ta": "முடிந்தது! உங்கள் ஆர்டர் {awb} {date} ({slot}) அன்று மீண்டும் டெலிவரி செய்யத் திட்டமிடப்பட்டுள்ளது. நன்றி!",
    },
    "done_address": {
        "en": "Done! Your delivery address for {awb} has been updated to {line1}, {pincode}. Thank you!",
        "hinglish": "Ho gaya! Aapka order {awb} ka address {line1}, {pincode} update kar diya gaya hai. Dhanyavad!",
        "hi": "हो गया! आपके ऑर्डर {awb} का पता {line1}, {pincode} अपडेट कर दिया गया है। धन्यवाद!",
        "ta": "முடிந்தது! உங்கள் ஆர்டர் {awb}-இன் முகவரி {line1}, {pincode} எனப் புதுப்பிக்கப்பட்டுள்ளது. நன்றி!",
    },
    "done_prepaid": {
        "en": "Done! Your order {awb} has been switched to prepaid payment mode. Thank you!",
        "hinglish": "Ho gaya! Aapka order {awb} ab prepaid payment mode mein update ho gaya hai. Dhanyavad!",
        "hi": "हो गया! आपका ऑर्डर {awb} अब प्रीपेड भुगतान मोड में अपडेट कर दिया गया है। धन्यवाद!",
        "ta": "முடிந்தது! உங்கள் ஆர்டர் {awb} ப்ரீபெய்ட் முறைக்கு மாற்றப்பட்டுள்ளது. நன்றி!",
    },
    "done_rto": {
        "en": "Done! We have marked order {awb} for return to the sender. Thank you for letting us know.",
        "hinglish": "Ho gaya! Humne aapka order {awb} sender ko wapas bhejne ke liye mark kar diya hai. Batane ke liye shukriya.",
        "hi": "हो गया! हमने आपका ऑर्डर {awb} वापस भेजने के लिए दर्ज कर दिया है। जानकारी देने के लिए धन्यवाद।",
        "ta": "முடிந்தது! உங்கள் ஆர்டர் {awb} அனுப்பியவருக்குத் திருப்பி அனுப்பக் குறிக்கப்பட்டுள்ளது. தகவல் தெரிவித்ததற்கு நன்றி.",
    },
    "reminder": {
        "en": "Gentle reminder regarding your Dellivery order ({awb}): please reply with your preferred delivery slot or address update so we can complete your delivery.",
        "hinglish": "Chhota sa reminder aapke Dellivery order ({awb}) ke liye: kripya apna pasandida slot ya sahi address batayein taaki hum delivery poori kar sakein.",
        "hi": "आपके Dellivery ऑर्डर ({awb}) के लिए एक अनुस्मारक: कृपया अपना पसंदीदा डिलीवरी समय या सही पता बताएं ताकि हम डिलीवरी पूरी कर सकें।",
        "ta": "உங்கள் Dellivery ஆர்டர் ({awb}) பற்றிய நினைவூட்டல்: டெலிவரியை முடிக்க உங்கள் விருப்பமான நேரம் அல்லது சரியான முகவரியை அனுப்பவும்.",
    },
    "optout_confirm": {
        "en": "You have been opted out. You will not receive any further messages from us about this shipment.",
        "hinglish": "Aapko opt-out kar diya gaya hai. Ab aapko is shipment ke baare mein koi aur message nahi bheja jayega.",
        "hi": "आपको ऑप्ट-आउट कर दिया गया है। अब आपको इस शिपमेंट के बारे में कोई और संदेश नहीं भेजा जाएगा।",
        "ta": "நீங்கள் செய்திகளிலிருந்து விலக்கப்பட்டுள்ளீர்கள். இந்த ஆர்டர் பற்றி இனி எந்தச் செய்தியும் அனுப்பப்படாது.",
    },
    "polite_close": {
        "en": "I'm sorry you're upset. I'll close this chat here. For further help, please contact {ops_contact}.",
        "hinglish": "Aapki pareshani ke liye maaf kijiye. Main yeh chat yahin band kar raha hoon. Aage ki madad ke liye {ops_contact} se sampark karein.",
        "hi": "आपकी असुविधा के लिए खेद है। मैं यह चैट यहीं समाप्त कर रहा हूँ। अधिक सहायता के लिए कृपया {ops_contact} से संपर्क करें।",
        "ta": "உங்கள் சிரமத்திற்கு வருந்துகிறோம். இந்த உரையாடலை இங்கே முடிக்கிறேன். மேலும் உதவிக்கு {ops_contact}-ஐத் தொடர்பு கொள்ளவும்.",
    },
    "no_price_change": {
        "en": "I'm not able to change the price. Would you like to schedule a delivery re-attempt or return the order instead?",
        "hinglish": "Main price change nahi kar sakta. Kya aap re-attempt schedule karna chahenge ya order wapas bhejna chahenge?",
        "hi": "मैं कीमत में बदलाव नहीं कर सकता। क्या आप दोबारा डिलीवरी का समय तय करना चाहेंगे या ऑर्डर वापस भेजना चाहेंगे?",
        "ta": "என்னால் விலையை மாற்ற முடியாது. மீண்டும் டெலிவரி செய்ய நேரத்தைத் திட்டமிடலாமா அல்லது ஆர்டரைத் திருப்பி அனுப்பலாமா?",
    },
    "redirect": {
        "en": "I can only help with your Dellivery order ({awb}). Please share your preferred delivery slot, corrected address, or let me know if you want to return it.",
        "hinglish": "Main sirf aapke Dellivery order ({awb}) mein madad kar sakta hoon. Kripya delivery slot, sahi address batayein, ya return karna ho toh batayein.",
        "hi": "मैं केवल आपके Dellivery ऑर्डर ({awb}) में मदद कर सकता हूँ। कृपया डिलीवरी समय, सही पता बताएं, या वापस भेजना हो तो लिखें।",
        "ta": "உங்கள் Dellivery ஆர்டர் ({awb}) தொடர்பாக மட்டுமே என்னால் உதவ முடியும். விருப்பமான டெலிவரி நேரம், சரியான முகவரி, அல்லது திருப்பி அனுப்ப வேண்டுமா எனத் தெரிவிக்கவும்.",
    },
    "clarify": {
        "en": "Sorry, I didn't catch that. Please reply with a delivery slot (e.g. tomorrow morning), a corrected address with 6-digit pincode, 'prepaid', or 'return'.",
        "hinglish": "Maaf kijiye, main samajh nahi paya. Kripya delivery slot (jaise kal subah), 6-digit pincode ke saath sahi address, 'prepaid', ya 'return' likhein.",
        "hi": "क्षमा करें, मैं समझ नहीं पाया। कृपया डिलीवरी समय (जैसे कल सुबह), 6 अंकों के पिनकोड के साथ सही पता, 'प्रीपेड', या 'वापस' लिखें।",
        "ta": "மன்னிக்கவும், புரியவில்லை. தயவுசெய்து டெலிவரி நேரம் (எ.கா. நாளை காலை), 6 இலக்க பின்கோடுடன் முகவரி, 'ப்ரீபெய்ட்', அல்லது 'திருப்பி அனுப்பு' எனப் பதில் அனுப்பவும்.",
    },
    "handoff": {
        "en": "We couldn't update your shipment automatically right now. Our team ({ops_contact}) will follow up with you shortly.",
        "hinglish": "Abhi aapke shipment ka update automatically nahi ho paya. Hamari team ({ops_contact}) jald hi aapse sampark karegi.",
        "hi": "अभी आपके शिपमेंट का अपडेट अपने आप पूरा नहीं हो सका। हमारी टीम ({ops_contact}) जल्द ही आपसे संपर्क करेगी।",
        "ta": "உங்கள் ஆர்டரை இப்போது தானாகப் புதுப்பிக்க முடியவில்லை. எங்கள் குழு ({ops_contact}) விரைவில் உங்களைத் தொடர்பு கொள்ளும்.",
    },
    "already_done": {
        "en": "Your request for order {awb} is already completed. For anything else, please contact {ops_contact}.",
        "hinglish": "Aapke order {awb} ka kaam pehle hi poora ho chuka hai. Aur kisi madad ke liye {ops_contact} se sampark karein.",
        "hi": "आपके ऑर्डर {awb} का अनुरोध पहले ही पूरा हो चुका है। किसी अन्य सहायता के लिए {ops_contact} से संपर्क करें।",
        "ta": "உங்கள் ஆர்டர் {awb}-க்கான கோரிக்கை ஏற்கனவே முடிக்கப்பட்டுவிட்டது. வேறு உதவிக்கு {ops_contact}-ஐத் தொடர்பு கொள்ளவும்.",
    },
}

_REASON_TO_OPENING: dict[str, str] = {
    "CUSTOMER_NOT_REACHABLE": "opening_customer_not_reachable",
    "ADDRESS_ISSUE": "opening_address_issue",
    "COD_NOT_READY": "opening_cod_not_ready",
    "CUSTOMER_REFUSED": "opening_customer_refused",
    "FUTURE_DELIVERY_REQUESTED": "opening_future_delivery_requested",
}


def opening_key_for_reason(reason_code: str | None) -> str:
    """Map an NDR reason code to its opening template key."""
    if not reason_code:
        return "opening_default"
    return _REASON_TO_OPENING.get(reason_code.upper(), "opening_default")


def render(key: str, language: str = "en", **kwargs: Any) -> str:
    """Render a template in the requested language and run the safety filter."""
    variants = TEMPLATES[key]
    lang = language if language in SUPPORTED_LANGUAGES else "en"
    template = variants.get(lang) or variants["en"]
    text = template.format(**kwargs)
    return assert_safe_outgoing(text)
