"""LangGraph nodes for the NDR rescue workflow. TMS writes happen only through `execute`."""

import inspect
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from langgraph.graph import END
from pydantic import BaseModel, TypeAdapter

from app.agent.prompts import (
    CONTACT_CHANGE_REPLIES,
    FALLBACK_REPLIES,
    OPT_OUT_REPLIES,
    SIGN_OFF_REPLIES,
    UNCONFIRMED_REPLIES,
    asks_if_ordered,
    asks_what_happened,
    build_confirmation_message,
    build_reply_prompt,
    build_system_prompt,
)
from app.agent.safety import (
    IST,
    detect_abuse_intent,
    detect_stop_intent,
    drop_copied,
    guard_outbound_reply,
    is_offer_request,
    mask_pii,
    mask_pii_with_map,
    merge_unit,
    restore_address,
    split_landmark,
    restore_tokens,
    slot_has_passed,
    validate_reattempt_date,
)
from app.agent.schemas import (
    ActionType,
    DeliverySlot,
    ExtractedEntities,
    Intent,
    Language,
    Outcome,
    ProposedAction,
    ValidationResult,
)
from app.agent.state import AgentMessage, AgentState
from app.core.config import get_settings

if TYPE_CHECKING:
    from app.services.resolution import ResolutionResult

logger = logging.getLogger(__name__)

ChatMessages = list[tuple[str, str]]
# llm(messages, schema) returns a schema instance, or reply text when schema is None. Sync or async.
LLMCallable = Callable[[ChatMessages, type[BaseModel] | None], Any]
LoadFn = Callable[[str], Awaitable[dict[str, Any] | None]]
SaveFn = Callable[[str, dict[str, Any]], Awaitable[None]]
# execute(awb, conversation_id, proposed) runs the action in the TMS.
ExecuteFn = Callable[[str, str, ProposedAction], Awaitable["ResolutionResult"]]

STATE_ADAPTER = TypeAdapter(AgentState)
HISTORY_LIMIT = 6
NOTHING_PENDING: AgentState = {"pending_action": None, "awaiting_confirmation": False}

INTENT_ACTIONS: dict[Intent, ActionType] = {
    Intent.RESCHEDULE: ActionType.REATTEMPT,
    Intent.ADDRESS_CORRECTION: ActionType.ADDRESS_UPDATE,
    Intent.LANDMARK: ActionType.ADDRESS_UPDATE,
    Intent.PREPAID: ActionType.PREPAID,
    Intent.REFUSAL: ActionType.RTO,
    Intent.NOT_ORDERED: ActionType.RTO,
    Intent.STATUS_ENQUIRY: ActionType.REDIRECT,
    Intent.OPT_OUT: ActionType.OPT_OUT,
    Intent.ABUSE: ActionType.CLOSE_POLITELY,
    Intent.DISCOUNT_REQUEST: ActionType.NO_PROMISE,
    Intent.OTHER: ActionType.REDIRECT,
}
REQUIRED_FIELDS: dict[Intent, tuple[str, ...]] = {
    Intent.RESCHEDULE: ("date", "slot"),
    Intent.ADDRESS_CORRECTION: ("address_line1", "city", "pincode"),
    # The TMS replaces the whole address, so a landmark alone cannot be sent.
    Intent.LANDMARK: ("landmark", "address_line1", "city", "pincode"),
}
MOCK_DETAIL = "mock"
# Actions that change the shipment: the brand must allow them and the customer must confirm them.
BRAND_GATED_ACTIONS = frozenset(
    {ActionType.REATTEMPT, ActionType.ADDRESS_UPDATE, ActionType.PREPAID, ActionType.RTO}
)

_RELATIVE_DAY_RE = re.compile(
    r"(?P<d2>day after tomorrow|\bparso\w*|(?<![\u0900-\u097f])परसों|நாளை\s*மறுநாள்|நாளன்னைக்கு)"
    r"|(?P<d1>\btomorrow\b|\bkal\b|\bna+lai?(?:kku)?\b|(?<![\u0900-\u097f])कल(?![\u0900-\u097f])|நாளை)"
    r"|(?P<d0>\btoday\b|\ba+j\b|\binnaikku\b|\bindru\b|(?<![\u0900-\u097f])आज(?![\u0900-\u097f])|இன்று|இன்னைக்கு)",
    re.IGNORECASE,
)
_WEEKDAY_RES = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\bmonday\b|\bsomva+r\b|सोमवार|திங்கள்|திங்கட்",
        r"\btuesday\b|\bmangalva+r\b|मंगलवार|செவ்வாய்",
        r"\bwednesday\b|\bbudhva+r\b|बुधवार|புதன்",
        r"\bthursday\b|\bguruva+r\b|गुरुवार|வியாழ",
        r"\bfriday\b|\bshukrava+r\b|शुक्रवार|வெள்ளி",
        r"\bsaturday\b|\bshaniva+r\b|शनिवार|சனி",
        r"\bsunday\b|\braviva+r\b|\bitva+r\b|रविवार|इतवार|ஞாயிறு|ஞாயிற்று",
    )
]
_YES = (
    r"(?:\b(?:yes|yep|yeah|ya|ok|okay|sure|confirm(?:ed)?|correct|right|perfect|haa?n?|haanji|ji|theek|thik|sahi"
    r"|bilkul|aama?m?|sari|go ahead|do it|book it|kar\s*d(?:o|ijiye|ijie|ena|en))\b"
    r"|हाँ|हां|जी|ठीक|सही|बिल्कुल|कन्फर्म|कर\s*(?:दो|दीजिए|दीजिये|दें)|ஆமாம்|ஆமா|ஆம்|சரி|உறுதி|செய்யுங்கள்)"
)
_NO = r"(?:\b(?:no|nope|nahi|nahin|illai)\b|नहीं|नही|இல்லை)"
_FILLER = r"(?:\b(?:it|is|its|it's|that|that's|thats|hai|please|pls|thanks|thank you|sir|madam)\b|हैं|है)"
_YES_RE = re.compile(rf"\W*{_YES}", re.IGNORECASE)
_NO_RE = re.compile(rf"\W*{_NO}", re.IGNORECASE)
_ONLY_YES_RE = re.compile(rf"{_YES}|{_FILLER}", re.IGNORECASE)
_ONLY_NO_RE = re.compile(rf"{_NO}|{_FILLER}", re.IGNORECASE)
# "Ok, but don't return it": read the action back again instead of taking the "ok" as a yes.
_HOLD_RE = re.compile(
    rf"{_NO}|\b(?:don['’]?t|not|mat|but|lekin|magar|wait|change|instead)\b|मत|लेकिन|बदल|வேண்டாம்|ஆனால்",
    re.IGNORECASE,
)
_CANCEL_RE = re.compile(r"\bcancel|कैंसल|रद्द|ரத்து", re.IGNORECASE)
_RETURN_RE = re.compile(r"\breturn|\bwa?a?pa?s|\bcancel|वापस|कैंसल|रद्द|ரத்து|திருப்பி", re.IGNORECASE)
# Thanks, goodbye and "nothing else". Matched on the customer's words, because the LLM can take them for a refusal.
_CLOSING_RE = re.compile(
    r"\b(?:thank\s?(?:s|you|u|q)|thanku|thnx|thx|tysm|shukriya|dhanyava+d|(?:good\s?)?bye|nothing (?:else|more)|no more help"
    r"|that'?s (?:all|it)|(?:aur )?kuch (?:aur )?(?:nahi|nahin)|bas(?: (?:itna )?hi)?|(?:bas )?ho gaya|done)\b"
    r"|धन्यवाद|शुक्रिया|थैंक\s?यू|थैंक्स|(?:और )?कुछ (?:और )?नहीं|बस|हो गया|நன்றி|அவ்வளவுதான்|போதும்",
    re.IGNORECASE,
)
_CLOSING_FILLER_RE = re.compile(
    rf"{_YES}|{_FILLER}|\b(?:thee?ke?|thike|so|very|much|a lot|all|good|great|nice|fine|cool|you|u|bhai|bro|and|aur|for|your"
    r"|the|help|now|ab|bahut|bohot|se)\b|बहुत|भाई",
    re.IGNORECASE,
)
_REFUSING_RE = re.compile(
    r"\b(?:reject|refus|rehne do|leave it|take it|send it|not needed)|नहीं|वापस|வேண்டாம்", re.IGNORECASE
)
# "Don't return it" and "change nothing" turn a return down.
_KEEP_PARCEL_RE = re.compile(
    r"\b(?:don['’]?t|do not|not|mat)\s+(?:(?:want|need|to|the|a|please)\s+){0,3}(?:return|cancel|wa?a?pa?s)"
    r"|\b(?:return|cancel|wa?a?pa?s)\w*\s+(?:mat|nahi|nahin)\b|(?:वापस|कैंसल|रद्द)\s*(?:मत|नहीं)"
    r"|\bkuch\s+(?:bhi\s+)?(?:mat|nahi)\s+badal|कुछ\s+(?:भी\s+)?(?:मत|नहीं)\s+बदल"
    r"|\b(?:don['’]?t|do not)\s+change|\bno changes?\b|திருப்பி\s*அனுப்ப\s*வேண்டாம்",
    re.IGNORECASE,
)
_DELIVER_RE = re.compile(
    r"\bdeliver|\bbhej\s?(?:do|dena|dijiye|dijie|den)\b|\bde\s?(?:do|dena|dijiye|dijie)\b|\ble\s?aa?o\b|\bbring it\b"
    r"|\b(?:i|we)\s+(?:do\s+)?(?:want|need)\s+(?:it|this|the|my)\b|\bchahiye\b"
    r"|डिलीवर|डिलिवर|भेज\s*(?:दो|दीजिए|दीजिये|दें)|चाहिए|டெலிவரி|கொண்டு\s*வா|\bஅனுப்புங்கள்",
    re.IGNORECASE,
)
# "Haan, bhej do" can also mean "yes, send it back", so the return is read out again.
_YES_SEND_RE = re.compile(r"\bbhej\s?\w+|भेज\s*\S+|அனுப்புங்கள்", re.IGNORECASE)
# "Don't deliver", "nahi chahiye". "Nahi, chahiye" and "nahi nahi deliver kijiye" are not matched.
_NO_DELIVERY_RE = re.compile(
    r"\b(?:don['’]?t|do not|not|never|mat|no)\s+(?:\w+\s+)?(?:deliver|want|need|send|bhej|come|aana|aao|aaiye)"
    r"|\b(?:deliver\w*|bhej\w*)\s+(?:\w+\s+)?(?:mat|nahi|nahin)\b|\bnahi[n]?\s+(?:\w+\s+)?chahiye|\bchahiye\s+(?:hi\s+)?nahi"
    r"|नहीं\s*चाहिए|मत\s*भेज|(?:डिलीवर\w*|भेज\w*)\s*(?:मत|नहीं)|வேண்டாம்",
    re.IGNORECASE,
)

# A request in the first place, not a remark such as "why did you deliver it?" or "the delivery boy came".
_DELIVERY_REQUEST_RE = re.compile(
    r"(?:^|[.!?,;\n]|\b(?:please|pls|just|kindly|(?:can|could|will) you|you can|and|so|then|but)\b)\s*(?:(?:please|just)\s+)?"
    r"(?:deliver|bring|come)\b"
    r"|\bdeliver\w*\s+(?:\w+\s+){0,2}(?:kar\s?(?:do|dena|dijiye|dijie|den)|kijiye|karo|karwa)\b"
    r"|\bbhej\s?(?:do|dena|dijiye|dijie|den)\b"
    r"|(?:डिलीवर|डिलिवर)\S*\s+कर|भेज\s*(?:दो|दीजिए|दीजिये|दें)|டெலிவரி\s*செய்யுங்கள்|அனுப்புங்கள்|கொண்டு\s*வா",
    re.IGNORECASE,
)

# "My number is different", "alternate number", "call me on this number". It has to be about a number:
# "wrong phone" can be the product, and an order or flat number is something else.
_NUMBER = r"(?:\bnumbers?\b|\bnumbar\b|\bnambar\b|नंबर|नम्बर|நம்பர்|எண்)"
_CHANGED = (
    r"(?:\b(?:different|chang\w*|updat\w*|wrong|incorrect|alternat\w*|another|other|new|old|alag|galat|naya|nay[ai]"
    r"|purana|d(?:oo|u)sr[aie]|badal\w*|not my)\b|अलग|गलत|ग़लत|नया|पुराना|दूसर|बदल|வேற|தவறு|தப்பு|புது|பழைய|மாற|மாத்த)"
)
_CONTACT_CHANGE_RE = re.compile(
    rf"{_CHANGED}\S*\s+(?:\S+\s+){{0,3}}?{_NUMBER}|{_NUMBER}\S*\s+(?:\S+\s+){{0,4}}?{_CHANGED}"
    r"|\b(?:call|contact|reach|ring)\s+(?:me\s+)?(?:(?:on|at)\s+)?(?:this\s+(?:\w+\s+)?number|\+?\d{6})"
    r"|\bwhats\s?app\s+only\b|\b(?:only|sirf)\s+(?:for\s+|on\s+)?whats\s?app\b|\bwhats\s?app\s+(?:ke\s+liye\s+)?(?:hi|sirf)\b"
    r"|\bi[s]{1,2}\s+number\s+(?:pe|par|pr)\b|इस\s+(?:नंबर|नम्बर)\s+(?:पर|पे)"
    r"|\b(?:phone|mobile)\s+(?:and|aur|&)\s+whats\s?app\s+(?:are|is|dono)?\s*(?:different|alag)\b",
    re.IGNORECASE,
)
_OTHER_NUMBER_RE = re.compile(
    r"\b(?:order|tracking|awb|parcel|invoice|house|flat|door|plot|floor|street|gali|card|pin|seat|model)\s*(?:number|no)\b"
    r"|(?:घर|मकान|फ्लैट|ऑर्डर|गली)\s*(?:का\s*)?(?:नंबर|नम्बर)|(?:வீட்டு|கதவு|ஆர்டர்)\s*(?:எண்|நம்பர்)",
    re.IGNORECASE,
)
_ADDRESS_WORD_RE = re.compile(
    r"\b(?:add?ress|pata|pat[ae]y?|house|home|ghar|flat|door|building|street|road|gali|area|place|location|landmark"
    r"|pin\s?code|near|shifted|moved)\b|पत[ाे]|घर|मकान|फ्लैट|गली|पिन|முகவரி|வீடு|வீட்டு|தெரு|பின்கோடு",
    re.IGNORECASE,
)

# What may follow a "yes": the delivery, its day and slot, the address, the payment or the return.
_ABOUT_ACTION_RE = re.compile(
    r"\b(?:deliver\w*|send|bring|come|book\w*|schedule\w*|update\w*|proceed|return\w*|wa?a?pa?s|cancel\w*|seller|back"
    r"|pay|payment|online|link|upi|cash|cod|parcel|package|order|address|pata|date|day|time|slot|details?"
    r"|i|we|me|my|this|the|a|for|on|at|by|in|to|of|then|so|and|now|all|want|need|works?|will|be|am|are|there|here|home"
    r"|available|good|great|fine|noted|agree\w*|soon|asap|quickly|early|next|day after"
    r"|morning|afternoon|evening|subah|dopahar|dop[ae]hr|sha+m|raat|kaalai|madhiyam|maalai"
    r"|jan\w*|feb\w*|mar(?:ch)?|apr\w*|may|june?|july?|aug\w*|sep\w*|oct\w*|nov\w*|dec\w*|\d+(?:st|nd|rd|th|am|pm)?|am|pm|baje"
    r"|bhai|bhaiya|bhej\w*|kar\w*|do|den|dena|dijiye|dijie|dijiyega|de|chahiye|aa|aao|aana|jao|jana|jaiye|jaldi|le"
    r"|ko|ke|ki|ka|mein|me|par|pe|se|hi|yeh|ye|yahi|wahi|mujhe|mera|meri|humein|ghar|rahunga|rahungi|hoon|hun)\b"
    r"|डिलीवर\S*|डिलिवर\S*|भेज\S*|कर\S*|चाहिए|सुबह|दोपहर|शाम|(?<!\S)(?:में|को|के|की|का|पर|से|ही|यह|ये|यही|मुझे|मेरा|मेरी|दो|दें|दीजिए|दीजिये"
    r"|आ|आइए|आओ|जाइए|जाओ|जाना|वापस|पार्सल|पता|ऑर्डर|ऑनलाइन|पेमेंट|लिंक|अपडेट|बुक|बजे|जल्दी|घर|भाई|भैया)(?=[\s.,!।]|$)"
    r"|வேண்டும்|காலை|மதியம்|மாலை|மறுநாள்|(?:திங்கட்|செவ்வாய்|புதன்|வியாழக்|வெள்ளிக்|சனிக்)?கிழமை|வாருங்கள்|வாங்க|அனுப்பு\S*|டெலிவரி"
    r"|கொண்டு\s*வா\S*|திருப்பி|பார்சல்\S*|முகவரி\S*|ஆன்லைன்\S*",
    re.IGNORECASE,
)
# "Ok, I will tell you later" agrees to nothing.
_UNDECIDED_RE = re.compile(
    r"\b(?:let me|later|maybe|perhaps|might|ask|think|check|tell|see|confirm later|dekh\w*|soch\w*|puch\w*|pooch\w*|bata\w*|baad)\b"
    r"|सोच|पूछ|देख|बता|बाद\s+में|யோசி|கேட்|பிறகு|அப்புறம்|சொல்கிறேன்|சொல்றேன்",
    re.IGNORECASE,
)

# "Who won the match", "ek accha phone batao": asked of us, so it does not explain a missed call.
_ASKING_RE = re.compile(
    r"[?？]|\b(?:who|what|which|when|where|why|how|recommend|suggest|tell me|kaun|kya|kaise|kahan|kitna|kitne|bata\s?(?:o|do|iye|ao))\b"
    r"|(?:कौन|क्या|कैसे|कहाँ|कहां|कितन)|बताओ|बताइए|बता\s*दो|சொல்லுங்கள்|பரிந்துரை|யார்|என்ன|எப்படி|எங்கே",
    re.IGNORECASE,
)
_PAY = r"(?:\bpay(?:ments?|ing)?\b|\bbhugtan\b|\bpais[ae]\b|भुगतान|पेमेंट|पेमेन्ट|पैसे|பணம்|செலுத்த|கட்டண|பேமெண்ட்)"
_ONLINE = r"(?:\bonline\b|\bupi\b|\b(?:gpay|google pay|phonepe|paytm)\b|ऑनलाइन|यूपीआई|ஆன்லைன்)"
_PAY_ONLINE_RE = re.compile(
    rf"{_ONLINE}.{{0,30}}?{_PAY}|{_PAY}.{{0,30}}?{_ONLINE}|\bpayment link\b|पेमेंट लिंक", re.IGNORECASE
)
# "I can't pay online", "online payment nahi karna", "I already paid online".
_NOT_PAY_ONLINE_RE = re.compile(
    r"\b(?:don['’]?t|do not|can['’]?t|cannot|can not|won['’]?t|not|never)\s+(?:\w+\s+){0,3}(?:pay|online)"
    rf"|(?:{_ONLINE}|{_PAY}).{{0,30}}?(?:\b(?:nahi|nahin|mat|not|fail\w*)\b|नहीं|मत|வேண்டாம்|முடியாது|இல்லை)"
    r"|\b(?:already|paid|kar di(?:ya|a)|ho ga?ya)\b|कर\s*दिया|हो\s*गया|செலுத்திவிட்டேன்",
    re.IGNORECASE,
)

# Hindi in Roman letters. One of these words is enough. Words that are also English ("main", "hi", "do",
# "band", "mat") are left out.
_HINDI_WORD_RE = re.compile(
    r"\b(?:nahi|nahin|nhi|hai|hain|hoon|tha|thi|kar(?:o|na|do|dena|unga|enge)|kijiye|karwa\w*|chahiye|bhej\w*|kal|parso|aaj|abhi"
    r"|subah|sha+m|dopahar|dopehar|mujhe|mera|meri|mere|maine|humara|hamara|humein|hume|aap|aapka|aapke|aapki|yeh|woh|kya|kyun|kyu"
    r"|kaun|kaise|kab|kahan|bata\s?(?:o|do|iye|na)|wapas|vapas|galat|sahi|haa?n|haanji|theek|thik|accha|acha|lekin|magar|toh"
    r"|lunga|lungi|dunga|dungi|dena|dijiye|jao|aao|aana|jaiye|shukriya|dhanyavaad|rakh\w*|mein|bahut|bohot|kuch|baad|raat|tum|bekaa?r|rehne)\b",
    re.IGNORECASE,
)
# Also found in the names of places ("Chai ki Tapri"), so two are needed.
_HINDI_PARTICLE_RE = re.compile(r"\b(?:ka|ke|ki|ko|paas|pe|se|bhai|bhaiya|ghar|pata)\b", re.IGNORECASE)

# Plain answers to "did you or someone at home order it?".
_NOT_ORDERED_RE = re.compile(
    r"^\W*(?:no|nope|nahi|nahin|नहीं|இல்லை)\W*$|\b(?:not|never|didn['’]?t|did not)\s+(?:\w+\s+)?order"
    r"|\border\s+(?:hi\s+)?(?:nahi|nahin)\b|ऑर्डर\s+(?:ही\s+)?नहीं|ஆர்டர்\s+செய்யவில்லை",
    re.IGNORECASE,
)
_ORDERED_RE = re.compile(r"^\W*(?:yes|yeah|yep|haa?n|ji|हाँ|हां|जी|ஆம்|ஆமாம்)(?:\s+(?:ji|जी|i did|we did))?\W*$", re.IGNORECASE)
# First digits of the pincodes in the pilot's ten cities. 4006 and 4007 are Thane and Navi Mumbai.
_PINCODE_CITIES = {
    "4000": "Mumbai", "4001": "Mumbai", "110": "Delhi", "560": "Bengaluru", "302": "Jaipur", "411": "Pune",
    "641": "Coimbatore", "226": "Lucknow", "500": "Hyderabad", "600": "Chennai", "800": "Patna",
}


_VALID_PINCODE_RE = re.compile(r"(?<!\d)(?![0०])\d{3}[ -]?\d{3}(?!\d)")
# A message of only digits, digits after the word "pincode", or a lone group of 5 or 7 digits.
_PINCODE_TRY_RE = re.compile(
    r"\A\W*(?P<only>\d(?: ?\d){2,8})\W*\Z"
    r"|(?:\bpin(?: ?code)?|पिन(?: ?कोड)?|பின்(?: ?கோடு?)?)\W*(?:(?:is|no|number|hai|है)\W+)?(?P<named>\d(?:[ -]?\d)*)"
    r"|(?<!\d)(?P<odd>\d{5}|\d{7})(?!\d)",
    re.IGNORECASE,
)
_SIX_RE = re.compile(r"(?<!\d)6(?!\d)|\bsix\b|\bch+a?he?\b|छह|छः|ஆறு", re.IGNORECASE)
# A reply that says the request went through.
_CLAIM_RE = re.compile(
    r"\bproceed(?:ing)? with\b|\bconfirmed\b|\bupdated\b|\b(?:confirm|update) (?:ho|kar) (?:ga|di|chuk)\w*"
    r"|(?:अपडेट|कन्फर्म) (?:हो|कर) (?:ग|दि|दी|चुक)|पुष्टि हो|புதுப்பிக்கப்பட்ட|உறுதி செய்யப்பட்ட",
    re.IGNORECASE,
)
_ASK_RE = re.compile(
    r"\?|\b(?:please|share|send|tell|provide|kripya|bata\w*|bhej\w*)\b|कृपया|बता|भेज|தயவு|சொல்|அனுப்ப|பகிர", re.IGNORECASE
)
_FIELD_RES = {
    field: re.compile(pattern, re.IGNORECASE)
    for field, pattern in {
        "date": r"\b(?:date|day|when|din|kab|tareekh|tarikh)\b|तारीख|दिन|कब|தேதி|நாள்",
        "slot": r"\b(?:slot|time|morning|afternoon|evening|samay)\b|समय|स्लॉट|நேர",
        "address_line1": r"\b(?:address|house|flat|street|pata)\b|पता|முகவரி",
        "landmark": r"\blandmark\b|लैंडमार्क|அடையாள",
        "city": r"\b(?:city|shehar)\b|शहर|நகர",
        "pincode": r"\bpin(?: ?code)?\b|पिन|பின்",
    }.items()
}
_FIELD_NAMES: dict[Language, dict[str, str]] = {
    Language.EN: {
        "date": "delivery date", "slot": "time slot", "address_line1": "house number and street",
        "landmark": "landmark", "city": "city", "pincode": "valid 6-digit pincode",
    },
    Language.HI: {
        "date": "डिलीवरी की तारीख", "slot": "समय", "address_line1": "मकान नंबर और सड़क",
        "landmark": "लैंडमार्क", "city": "शहर", "pincode": "सही 6 अंकों का पिनकोड",
    },
    Language.HINGLISH: {
        "date": "delivery ki date", "slot": "time slot", "address_line1": "house number aur street",
        "landmark": "landmark", "city": "city", "pincode": "sahi 6-digit pincode",
    },
    Language.TA: {
        "date": "டெலிவரி தேதி", "slot": "நேரம்", "address_line1": "வீட்டு எண் மற்றும் தெரு",
        "landmark": "அடையாளம்", "city": "நகரம்", "pincode": "சரியான 6 இலக்க பின்கோடு",
    },
}
_WRONG_PINCODE_REPLIES: dict[Language, str] = {
    Language.EN: "That pincode does not look right, it must have 6 digits.",
    Language.HI: "यह पिनकोड सही नहीं लग रहा, इसमें 6 अंक होने चाहिए।",
    Language.HINGLISH: "Yeh pincode sahi nahi lag raha, isme 6 digits hone chahiye.",
    Language.TA: "இந்த பின்கோடு சரியாக இல்லை, அதில் 6 இலக்கங்கள் இருக்க வேண்டும்.",
}
_ASK_REPLIES: dict[Language, str] = {
    Language.EN: "Please send: {fields}.",
    Language.HI: "कृपया भेजें: {fields}।",
    Language.HINGLISH: "Please bhejein: {fields}.",
    Language.TA: "தயவுசெய்து அனுப்பவும்: {fields}.",
}


class Extraction(BaseModel):
    """Structured LLM output for one customer turn."""

    language: Language
    intent: Intent
    entities: ExtractedEntities


class LLMConfigError(RuntimeError):
    """OpenAI settings are missing. Raised, not hidden behind a fallback reply."""


# --- LLM ---------------------------------------------------------------------


@lru_cache(maxsize=1)
def _chat_model() -> Any:
    settings = get_settings()
    if not settings.openai_api_key or not settings.openai_model:
        raise LLMConfigError("Set OPENAI_API_KEY and OPENAI_MODEL")
    from langchain_openai import ChatOpenAI  # imported late so tests need no OpenAI setup

    return ChatOpenAI(
        model=settings.openai_model, api_key=settings.openai_api_key, temperature=0, timeout=20
    )


async def openai_llm(messages: ChatMessages, schema: type[BaseModel] | None = None) -> Any:
    model = _chat_model()
    if schema:
        return await model.with_structured_output(schema).ainvoke(messages)
    return (await model.ainvoke(messages)).content


async def _call_llm(llm: LLMCallable, messages: ChatMessages, schema: type[BaseModel] | None) -> Any:
    result = llm(messages, schema)
    return await result if inspect.isawaitable(result) else result


# --- Pure helpers ------------------------------------------------------------


def _new_customer_messages(state: AgentState) -> list[AgentMessage]:
    """Customer messages received since the last reply."""
    pending: list[AgentMessage] = []
    for message in reversed(state.get("messages", [])):
        if message["role"] != "customer":
            break
        pending.insert(0, message)
    return pending


def _customer_text(state: AgentState) -> str:
    return "\n".join(m["content"] for m in _new_customer_messages(state))


def parse_timestamp(raw: str | None) -> datetime:
    """Parse an ISO 8601 message time as IST, or return now when there is none."""
    if not raw:
        return datetime.now(IST)
    parsed = datetime.fromisoformat(raw)
    return parsed.astimezone(IST) if parsed.tzinfo else parsed.replace(tzinfo=IST)


def _chosen_language(state: AgentState) -> Language | None:
    """Return the language the customer picked for the latest message that has one."""
    chosen = [m["language"] for m in _new_customer_messages(state) if m.get("language")]
    return Language(chosen[-1]) if chosen else None


def _message_time(state: AgentState) -> datetime:
    """IST time of the latest customer message, or now if it has no timestamp."""
    messages = _new_customer_messages(state)
    return parse_timestamp(messages[-1].get("timestamp") if messages else None)


def _plain_answer(text: str) -> bool | None:
    """Return True for a message that only says yes, False for only no, None for anything else."""
    if "?" in text:
        return None
    if _YES_RE.search(text) and not re.search(r"\w", _ONLY_YES_RE.sub(" ", text)):
        return True
    if _NO_RE.search(text) and not re.search(r"\w", _ONLY_NO_RE.sub(" ", text)):
        return False
    return None


def _confirms(text: str, action: ActionType) -> bool:
    """Return True when the customer agrees to the action that was read back.

    More words may follow only if they are about the action ("yes, deliver tomorrow") or a phone
    number. Anything else ("ok, let me ask my wife") is not a yes, and the action is read back again.
    For a return, which cannot be undone, they must be about the return: "yes, I want it" is not a yes to that.
    """
    if (answer := _plain_answer(text)) is not None:
        return answer
    if "?" in text or not _YES_RE.match(text) or _HOLD_RE.search(text) or _UNDECIDED_RE.search(text):
        return False
    if not _mentions_contact_change(text):
        rest = text
        for pattern in (_ONLY_YES_RE, _CLOSING_RE, _RELATIVE_DAY_RE, *_WEEKDAY_RES, _ABOUT_ACTION_RE):
            rest = pattern.sub(" ", rest)
        if re.search(r"\w", rest):
            return False
    return bool(_RETURN_RE.search(text)) if action is ActionType.RTO else not _CANCEL_RE.search(text)


def _is_closing(text: str) -> bool:
    """Return True for a message with only thanks, a goodbye or "nothing else"."""
    if "?" in text or not _CLOSING_RE.search(text):
        return False
    rest = _CLOSING_FILLER_RE.sub(" ", _CLOSING_RE.sub(" ", text))
    return not re.search(r"\w", re.sub(_NO, " ", rest, flags=re.IGNORECASE))


def _sounds_like_closing(text: str) -> bool:
    """Return True for closing words with a few others, but nothing that refuses the parcel."""
    rest = _CLOSING_RE.sub(" ", text)
    refuses = any(pattern.search(rest) for pattern in (_HOLD_RE, _RETURN_RE, _REFUSING_RE))
    return rest != text and len(text.split()) <= 8 and "?" not in text and not refuses


def _rejects_return(text: str) -> Intent | None:
    """After "return this parcel?": RESCHEDULE when they want it delivered, OTHER when they only say no."""
    if "?" in text:
        return None
    rest = _KEEP_PARCEL_RE.sub(" ", text)
    if _RETURN_RE.search(rest) or _NO_DELIVERY_RE.search(rest):
        return None
    if rest == text and _YES_RE.match(text):
        rest = _YES_SEND_RE.sub(" ", rest)
        text = rest
    if _DELIVER_RE.search(rest):
        return Intent.RESCHEDULE
    return Intent.OTHER if rest != text or _is_closing(text) else None


def _asks_for_delivery(text: str, found: dict[str, Any]) -> bool:
    """Return True when they want the parcel, whatever the LLM called it: "my brother ordered it, deliver it".

    A request to deliver or a full day and slot counts, unless they also refuse it or ask for a return.
    """
    rest = _KEEP_PARCEL_RE.sub(" ", text)
    if _RETURN_RE.search(rest) or _NO_DELIVERY_RE.search(rest) or re.search(r"\bback\b", rest, re.IGNORECASE):
        return False
    return bool(_DELIVERY_REQUEST_RE.search(rest)) or {"date", "slot"} <= found.keys()


def _mentions_contact_change(text: str) -> bool:
    """Return True when they mention another phone number for us to use."""
    return bool(_CONTACT_CHANGE_RE.search(text)) and not (
        _OTHER_NUMBER_RE.search(text) or is_offer_request(text) or detect_abuse_intent(text)
    )


def _asks_to_pay_online(text: str) -> bool:
    """Return True for a clear wish to pay online: "No cash. Can I pay online?"."""
    clauses = re.split(r"[.!?,;।\n]+", text)
    return any(_PAY_ONLINE_RE.search(clause) for clause in clauses) and not any(
        _NOT_PAY_ONLINE_RE.search(clause) for clause in clauses if _PAY_ONLINE_RE.search(clause)
    )


def _only_contact_change(text: str, intent: Intent) -> bool:
    """Return True when the number may be all it is about. "My address and number are wrong" is about the address."""
    if INTENT_ACTIONS[intent] is ActionType.ADDRESS_UPDATE:
        return not _ADDRESS_WORD_RE.search(text)
    return intent in (Intent.OTHER, Intent.STATUS_ENQUIRY, Intent.RESCHEDULE)


def _script_language(text: str) -> Language | None:
    if re.search(r"[\u0b80-\u0bff]", text):
        return Language.TA
    return Language.HI if re.search(r"[\u0900-\u097f]", text) else None


def _is_hinglish(text: str) -> bool:
    """Return True for Hindi in Roman letters, which the LLM often takes for English."""
    return bool(_HINDI_WORD_RE.search(text)) or len(set(_HINDI_PARTICLE_RE.findall(text.lower()))) >= 2


def _text_language(text: str) -> Language | None:
    """Return the language that the script or the words show, or None when it could be English."""
    return _script_language(text) or (Language.HINGLISH if _is_hinglish(text) else None)


def _resolve_language(text: str, detected: Language, previous: Language | None) -> Language:
    """Let the script and clear Hindi words decide; keep the previous language for '25' or an emoji."""
    if shown := _text_language(text):
        return shown
    if previous and not re.search(r"[A-Za-z]", text):
        return previous
    return Language.HINGLISH if detected is Language.HI else detected


def resolve_date(text: str, entities: ExtractedEntities, now: datetime) -> str | None:
    """Turn the requested day into YYYY-MM-DD.

    The LLM only decides whether a day was requested ("kal" can also mean yesterday).
    A single unambiguous day word in the text overrides the LLM's arithmetic.
    """
    offset = entities.day_offset
    if offset is None and entities.date is None:
        return None
    relative = {int(m.lastgroup[1]) for m in _RELATIVE_DAY_RE.finditer(text) if m.lastgroup}
    weekdays = [day for day, pattern in enumerate(_WEEKDAY_RES) if pattern.search(text)]
    if len(relative) == 1:
        offset = relative.pop()
    elif not relative and len(weekdays) == 1:
        offset = (weekdays[0] - now.weekday()) % 7 or 7
    if offset is None:
        return entities.date
    return (now + timedelta(days=offset)).date().isoformat() if 0 <= offset <= 365 else None


def _is_wrong_pincode(text: str) -> bool:
    """Return True when the customer typed a pincode that does not have 6 digits, such as "56004"."""
    if _VALID_PINCODE_RE.search(text) or not (match := _PINCODE_TRY_RE.search(text)):
        return False
    digits = re.sub(r"\D", "", match[match.lastgroup])
    return len(digits) != 6 or digits[0] in "0०"


def _sent_wrong_pincode(state: AgentState) -> bool:
    """Return True when a pincode is still missing because the one in this turn is not valid."""
    return "pincode" in (state.get("missing_fields") or ()) and _is_wrong_pincode(_customer_text(state))


def _clean_entities(
    entities: ExtractedEntities, text: str, masked: str, token_map: dict[str, str], now: datetime
) -> dict[str, Any]:
    """Return only the usable fields stated in this turn."""
    # The LLM may shorten "5600431" to a pincode that looks valid.
    pincode = "" if _is_wrong_pincode(text) else re.sub(r"\D", "", entities.pincode or "")
    line, landmark = split_landmark(entities.address_line1, entities.landmark)
    landmark, city = restore_tokens(landmark, token_map), restore_tokens(entities.city, token_map)
    found = {
        "date": resolve_date(text, entities, now),
        "slot": entities.slot,
        "address_line1": restore_address(line, masked, token_map, landmark=landmark, city=city),
        "landmark": landmark,
        "city": city,
        "pincode": pincode if re.fullmatch(r"[1-9][0-9]{5}", pincode) else None,
    }
    return {field: value for field, value in found.items() if value}


def _reply_language(state: AgentState) -> Language:
    language = state.get("language") or _text_language(_customer_text(state)) or Language.EN
    supported = state["brand_config"].languages
    return language if not supported or language in supported else supported[0]


def _can_reschedule(state: AgentState) -> bool:
    return ActionType.REATTEMPT in state["brand_config"].allowed_actions


def _reply_task(state: AgentState) -> str:
    entities = state["entities"]
    validation = state.get("validation_result")
    errors = ", ".join(validation.errors) if validation else ""
    if missing := state.get("missing_fields"):
        known = [name for name, value in entities.model_dump().items() if value and name not in missing]
        pincode = ""
        if _sent_wrong_pincode(state):
            pincode = (
                "The pincode provided is invalid or incomplete. Politely tell the customer it must be a 6-digit "
                "pincode and ask for a valid 6-digit pincode. Do NOT say you will proceed with delivery. "
            )
        elif "pincode" in missing:
            pincode = "Ask for a valid 6-digit pincode. Do NOT say you will proceed with delivery. "
        return (
            f"{pincode}Ask only for: {', '.join(missing)}. Problem: {errors}. "
            f"Already known, do not ask: {', '.join(known) or 'none'}. "
            "Dates must be within 3 days from today and not a Sunday."
        )
    outcome = state["outcome"]
    if outcome is None:
        return "Offer help with the delivery."
    done = "noted" if outcome.detail == MOCK_DETAIL else "confirmed"
    if outcome.action is ActionType.REATTEMPT:
        slot = f", {entities.slot.value}" if entities.slot else ""
        return f"Say the reattempt request for {entities.date}{slot} is {done}."
    return {
        ActionType.ADDRESS_UPDATE: f"Say the address update is {done}."
        + (" Then ask which day and time slot suits for delivery." if _can_reschedule(state) else ""),
        ActionType.PREPAID: f"Say the switch to online payment is {done}.",
        ActionType.RTO: f"Say the return of the parcel to the seller is {done}.",
        ActionType.CLOSE_POLITELY: (
            "Close the conversation calmly and politely, without arguing. "
            "Say the support team can help if needed. Ask nothing."
        ),
        ActionType.NO_PROMISE: (
            "Politely say the price cannot be changed here. "
            "Ask whether to deliver the parcel again or return it to the seller."
        ),
    }.get(
        outcome.action,
        "Say this request is not available here and point to brand support."
        if errors
        else "Steer back to the delivery: offer a new delivery day, a corrected address, online payment "
        "or a return. Point to brand support for anything else.",
    )


# --- Nodes -------------------------------------------------------------------


async def load_state(state: AgentState, load: LoadFn | None = None) -> AgentState:
    """Merge the saved snapshot with new input and reset per-turn fields.

    With `load`, pass only new messages: they are appended to the saved history.
    """
    saved = (await load(state["conversation_id"]) if load else None) or {}
    merged: dict[str, Any] = {
        "language": None, "intent": None, "entities": {}, "missing_fields": [], "outcome": None,
        "status": "pending", "human_takeover": False, "contact_change": False, "opted_out": False,
        "pending_action": None, "awaiting_confirmation": False,
    }
    merged |= {**saved, **state}
    merged["messages"] = [*saved.get("messages", []), *state.get("messages", [])]
    # A stale caller must not undo an opt-out or a takeover that is already saved.
    for flag in ("opted_out", "human_takeover"):
        merged[flag] = bool(saved.get(flag) or state.get(flag))
    merged |= {"proposed_action": None, "validation_result": None, "last_error": None}
    if not merged.get("brand_config"):
        raise ValueError("brand_config is required")
    return STATE_ADAPTER.validate_python(merged)


def _opt_out_update(state: AgentState) -> AgentState:
    """Record the opt-out, with one last message to confirm it."""
    language = _chosen_language(state) or _reply_language(
        {**state, "language": _text_language(_customer_text(state)) or state.get("language")}
    )
    confirmation: AgentMessage = {"role": "assistant", "content": OPT_OUT_REPLIES[language]}
    return {
        "messages": [*state["messages"], confirmation],
        "intent": Intent.OPT_OUT,
        "opted_out": True,
        "status": "opted_out",
        "missing_fields": [],
        **NOTHING_PENDING,
        "outcome": Outcome(action=ActionType.OPT_OUT, success=True),
    }


def pre_safety_stop(state: AgentState) -> AgentState:
    """Honour opt-out before any LLM call, even during human takeover."""
    if state["opted_out"]:
        return {}  # confirmed before, so nothing more is sent
    if any(detect_stop_intent(m["content"]) for m in _new_customer_messages(state)):
        return _opt_out_update(state)
    return {}


def route_after_safety(state: AgentState) -> str:
    silent = state["opted_out"] or state["human_takeover"] or not _new_customer_messages(state)
    return "persist_state" if silent else "llm_extract"


def _mask_history(state: AgentState, content: str) -> str:
    """Mask an earlier message. A read-back repeats the address, so that exact text is hidden too."""
    if line1 := state["entities"].address_line1:
        content = content.replace(line1, "[REDACTED_ADDRESS]")
    return mask_pii(content)


def _closing_update(booked: Outcome | None) -> AgentState:
    """End the chat politely. A completed action stays the outcome."""
    return {
        "intent": Intent.OTHER,
        "outcome": booked or Outcome(action=ActionType.CLOSE_POLITELY, success=True),
        "status": "resolved",
        **NOTHING_PENDING,
    }


def _contact_change_update(state: AgentState, language: Language) -> AgentState:
    """Hand the chat to a person, because the TMS cannot change a phone number. Nothing is written."""
    return {
        "intent": Intent.OTHER,
        "language": language,
        "outcome": None,
        "status": "escalated",
        "human_takeover": True,
        "missing_fields": [],
        **NOTHING_PENDING,
    }


def _abuse_update(state: AgentState, text: str, found: dict[str, Any] | None = None) -> AgentState:
    """Close politely, or read back a delivery if they also gave its day and slot.

    Either way an action that waits for a yes is dropped, so an abusive message never writes to the TMS.
    """
    found = found or {}
    wants_delivery = (
        {"date", "slot"} <= found.keys() and not found.keys() & {"address_line1", "pincode"}
        and _asks_for_delivery(text, found)
    )
    return {
        "intent": Intent.RESCHEDULE if wants_delivery else Intent.ABUSE,
        "entities": state["entities"].model_copy(update=found if wants_delivery else {}),
        "language": _chosen_language(state) or _text_language(text) or state.get("language"),
        "outcome": None,
        "status": "in_progress",
        "missing_fields": [],
        **NOTHING_PENDING,
    }


def _is_handing_over(state: AgentState) -> bool:
    """Return True when this turn passes the chat to a person without trying a TMS write."""
    return state["human_takeover"] and state["status"] == "escalated" and state.get("outcome") is None


def _plain_answer_update(state: AgentState, text: str) -> AgentState | None:
    """Handle a bare yes, no or thanks without the LLM, which might repeat old details or see a refusal."""
    answer, done = _plain_answer(text), state.get("outcome")
    booked = bool(done and done.success and done.action in BRAND_GATED_ACTIONS)
    update: AgentState = {
        "language": _chosen_language(state) or _text_language(text) or state.get("language"),
        "outcome": None,
        "status": "in_progress",
    }
    if state["awaiting_confirmation"] and answer is not None:
        # policy_check runs the pending action on a yes. A no drops it.
        return update if answer else {**update, **NOTHING_PENDING, "intent": Intent.OTHER}
    if state["awaiting_confirmation"] or state.get("missing_fields"):
        return None  # we still need an answer, so thanks alone does not end the chat
    if _is_closing(text) or (booked and answer is not None and done.action is not ActionType.ADDRESS_UPDATE):
        return {**update, **_closing_update(done if booked else None)}
    if not done or answer is None:
        return None
    if answer and done.action in (ActionType.NO_PROMISE, ActionType.ADDRESS_UPDATE):
        return {**update, "intent": Intent.RESCHEDULE}  # we offered a new delivery
    if done.action in BRAND_GATED_ACTIONS:
        return {**update, "intent": Intent.OTHER}
    return None


async def llm_extract(state: AgentState, llm: LLMCallable = openai_llm) -> AgentState:
    """Extract intent and entities from masked text, then merge into known entities."""
    text, now = _customer_text(state), _message_time(state)
    abusive = detect_abuse_intent(text)
    if not abusive and (update := _plain_answer_update(state, text)) is not None:
        return update
    # The map stays in this function: it is not logged, saved or sent.
    masked, token_map = mask_pii_with_map(text)
    awaiting, done = state["awaiting_confirmation"], state.get("outcome")
    pending = state.get("intent") if state.get("missing_fields") or awaiting else None
    if not pending and done and done.success and done.action is ActionType.ADDRESS_UPDATE:
        pending = Intent.RESCHEDULE  # the last reply asked for a delivery slot

    history, previous = state["messages"][: -len(_new_customer_messages(state))], ""
    messages: ChatMessages = [("system", build_system_prompt(f"{now:%A %Y-%m-%d %H:%M}", pending))]
    if history and history[-1]["role"] == "assistant":
        previous = _mask_history(state, history[-1]["content"])
        messages.append(("ai", previous))
    messages.append(("human", masked))

    try:
        result: Extraction = await _call_llm(llm, messages, Extraction)
        intent, language, entities = result.intent, result.language, result.entities
    except LLMConfigError:
        raise
    except Exception as exc:  # provider errors, refusals and invalid output all get a safe reply
        # Type only: provider and validation messages can contain customer text.
        logger.warning("llm_extract failed: %s", type(exc).__name__)
        if abusive:
            return _abuse_update(state, text)
        return {
            "last_error": f"llm_extract:{type(exc).__name__}",
            "outcome": None,
            "language": _chosen_language(state) or state.get("language"),
        }

    entities = entities.model_copy(update={
        field: drop_copied(getattr(entities, field), masked, previous)
        for field in ("address_line1", "landmark", "city")
    })
    found = _clean_entities(entities, text, masked, token_map, now)
    if "address_line1" in found:
        found["address_line1"] = merge_unit(found["address_line1"], state["entities"].address_line1)
    if abusive:
        return _abuse_update(state, text, found)
    if awaiting and _YES_RE.match(text):
        # "Yes, please do": the LLM may copy the address from our own message. Keep only what is new.
        for field in ("address_line1", "landmark", "city"):
            if field in found and found[field].casefold() not in text.casefold():
                del found[field]

    unclear = intent in (Intent.OTHER, Intent.STATUS_ENQUIRY)
    returning = awaiting and (held := state.get("pending_action")) and held.action is ActionType.RTO
    rejected = _rejects_return(text) if returning else None
    closing = not awaiting and not found and (unclear or intent is Intent.REFUSAL) and _sounds_like_closing(text)
    contact_change = _mentions_contact_change(text)
    if contact_change and _only_contact_change(text, intent) and not (awaiting and _confirms(text, state["pending_action"].action)):
        if not found and not _asks_for_delivery(text, found):
            return _contact_change_update(state, _chosen_language(state) or _resolve_language(
                text, language, state.get("language")
            ))
        if found.keys() <= {"date", "slot"}:
            intent = Intent.RESCHEDULE  # they also said when to come, so book that
    elif (unclear or intent is Intent.REFUSAL) and is_offer_request(text):
        intent = Intent.DISCOUNT_REQUEST
    elif (
        (unclear or intent is Intent.RESCHEDULE) and not found and _asks_to_pay_online(text)
        and not (done and done.success and done.action is ActionType.PREPAID)
    ):
        intent = Intent.PREPAID  # the LLM does not always see it, and a "yes" would then change nothing
    elif (
        len(history) == 1 and asks_if_ordered(history[0]["content"]) and not found
        and (unclear or intent is Intent.REFUSAL) and not _asks_for_delivery(text, found)
        and (_NOT_ORDERED_RE.search(text) or _ORDERED_RE.match(text))
    ):
        intent = Intent.NOT_ORDERED if _NOT_ORDERED_RE.search(text) else Intent.RESCHEDULE
    elif rejected and (unclear or intent in (Intent.REFUSAL, Intent.NOT_ORDERED)):
        intent = rejected  # the return is dropped at once, never asked again
    elif not returning and intent in (Intent.REFUSAL, Intent.NOT_ORDERED) and _asks_for_delivery(text, found):
        intent = Intent.RESCHEDULE  # a return cannot be undone, so a wrong label must not start one
    elif (
        len(history) == 1 and asks_what_happened(history[0]["content"]) and not found.get("address_line1")
        and unclear and not _ASKING_RE.search(text)
    ):
        intent = Intent.RESCHEDULE  # "I was in a meeting": they explained the missed call, so ask when to come
    elif closing:
        intent = pending or Intent.OTHER
    elif unclear and not pending and found.get("address_line1"):
        intent = Intent.ADDRESS_CORRECTION  # "I live at ..." without saying that the address is wrong
    elif awaiting and unclear:
        # Without new details, a "no" drops the action and anything else gets the read-back again.
        intent = Intent.OTHER if _NO_RE.match(text) and not found else pending
    elif pending and (intent is Intent.OTHER or (not found and _sent_wrong_pincode(state))):
        intent = pending
    elif pending is Intent.ADDRESS_CORRECTION and intent is Intent.LANDMARK:
        intent = pending
    if INTENT_ACTIONS[intent] is ActionType.ADDRESS_UPDATE and found and found.keys() <= {"date", "slot"}:
        intent = Intent.RESCHEDULE  # only a delivery time was given, so the address is not written again
    old = state["entities"]
    merged = old.model_copy(update=found)
    if old.pincode and merged.pincode != old.pincode and "city" not in found and _is_filled_city(state, old):
        merged = merged.model_copy(update={"city": None})  # policy_check fills in the new pincode's city
    booked = done and done.success and done.action in BRAND_GATED_ACTIONS

    # "Change it again" after a completed action needs new details, not a repeat of the old ones.
    if done and done.action is INTENT_ACTIONS[intent] and not found:
        merged = merged.model_copy(update=dict.fromkeys(REQUIRED_FIELDS.get(intent, ())))

    return {
        "intent": intent,
        "language": _chosen_language(state) or _resolve_language(text, language, state.get("language")),
        "entities": merged,
        "outcome": None,
        "status": "in_progress",
        # Someone who refuses the parcel needs no call, so there is nothing to update.
        "contact_change": state["contact_change"] or (
            contact_change and intent not in (Intent.REFUSAL, Intent.NOT_ORDERED, Intent.OPT_OUT)
        ),
        **(_closing_update(done if booked else None) if closing and intent is Intent.OTHER else {}),
    }


def _pincode_city(pincode: str | None) -> str | None:
    """Return the city of a pincode in one of the pilot's cities."""
    return next((city for start, city in _PINCODE_CITIES.items() if (pincode or "").startswith(start)), None)


def _city_for(state: AgentState, pincode: str | None) -> str | None:
    """Return the city for an address: the shipment's in the same postal district, else the pincode's own."""
    known_city, known = state.get("known_city"), state.get("known_pincode")
    if not pincode or (known and pincode[:3] == known[:3]):
        return known_city
    return _pincode_city(pincode) or (None if known else known_city)


def _is_filled_city(state: AgentState, entities: ExtractedEntities) -> bool:
    """Return True when the city may come from us and not from the customer, so a new pincode replaces it."""
    return bool(entities.city) and entities.city in (state.get("known_city"), _pincode_city(entities.pincode))


def _is_signing_off(state: AgentState) -> bool:
    """Return True when this turn only ends the chat. Every other turn is in progress at this point."""
    return state["status"] == "resolved" and state.get("intent") is Intent.OTHER and not (
        state.get("last_error") or state.get("proposed_action")
    )


def policy_check(state: AgentState) -> AgentState:
    """Map the intent to an action, validate it, and hold every TMS write until the customer confirms."""
    intent, entities = state.get("intent"), state["entities"]
    if state.get("last_error") or intent is None or _is_signing_off(state) or _is_handing_over(state):
        return {}

    action = INTENT_ACTIONS[intent]
    if action in BRAND_GATED_ACTIONS and action not in state["brand_config"].allowed_actions:
        error = f"action_not_allowed:{action.value}"
        return {
            "proposed_action": ProposedAction(action=ActionType.REDIRECT, reason=error),
            "validation_result": ValidationResult(is_valid=False, errors=[error]),
            "missing_fields": [],
            **NOTHING_PENDING,
        }

    missing = [field for field in REQUIRED_FIELDS.get(intent, ()) if not getattr(entities, field)]
    if "city" in missing and (city := _city_for(state, entities.pincode)):
        missing.remove("city")
        if entities.pincode:  # filled in only now, because a later pincode can change the city
            entities = entities.model_copy(update={"city": city})
    errors = [f"missing_{field}" for field in missing]
    if action is ActionType.REATTEMPT and slot_has_passed(entities.date, entities.slot, _message_time(state)):
        errors, missing = ["slot_already_passed", *errors], ["slot", *missing]
        entities = entities.model_copy(update={"slot": None})
        if slot_has_passed(entities.date, DeliverySlot.EVENING, _message_time(state)):  # nothing is left today
            missing = ["date", *missing]
            entities = entities.model_copy(update={"date": None})
    if action is ActionType.REATTEMPT and entities.date:
        date_errors = validate_reattempt_date(entities.date, _message_time(state)).errors
        if date_errors:
            errors = [*date_errors, *errors]
            missing = ["date", *missing]
            entities = entities.model_copy(update={"date": None})
    proposed = ProposedAction(action=action, entities=entities, reason=intent.value)
    held = action in BRAND_GATED_ACTIONS and not missing and not _is_confirmed(state, proposed)
    return {
        "entities": entities,
        "proposed_action": proposed,
        "validation_result": ValidationResult(is_valid=not errors, errors=errors),
        "missing_fields": missing,
        "pending_action": proposed if held else None,
        "awaiting_confirmation": held,
    }


def _is_confirmed(state: AgentState, proposed: ProposedAction) -> bool:
    """Return True for a yes to exactly the action and details that were read back."""
    pending = state.get("pending_action")
    return bool(
        state["awaiting_confirmation"]
        and pending
        and (pending.action, pending.entities) == (proposed.action, proposed.entities)
        and _confirms(_customer_text(state), proposed.action)
    )


def route_after_policy(state: AgentState) -> str:
    held = state.get("missing_fields") or state["awaiting_confirmation"]
    return "clarify_missing" if held else "tool_call"


def clarify_missing(state: AgentState) -> AgentState:
    """Hold the action until the customer gives the missing fields or confirms it."""
    return {"status": "in_progress", "outcome": None}


def _done(state: AgentState, action: ActionType, detail: str) -> AgentState:
    """Record a completed action. A new address also needs a delivery slot, so go on to that."""
    update: AgentState = {"outcome": Outcome(action=action, success=True, detail=detail), "status": "resolved"}
    entities = state["entities"]
    if (
        action is ActionType.ADDRESS_UPDATE
        and _can_reschedule(state)
        and entities.date
        and entities.slot
        and validate_reattempt_date(entities.date, _message_time(state)).is_valid
        and not slot_has_passed(entities.date, entities.slot, _message_time(state))
    ):
        # The slot is already known, so only a yes is needed.
        reattempt = ProposedAction(
            action=ActionType.REATTEMPT, entities=entities, reason=Intent.RESCHEDULE.value
        )
        update |= {
            "intent": Intent.RESCHEDULE, "pending_action": reattempt, "awaiting_confirmation": True,
        }
    return update


async def tool_call(state: AgentState, execute: ExecuteFn | None = None) -> AgentState:
    """Run the action in the TMS. Without `execute`, only record it (mock)."""
    proposed = state.get("proposed_action")
    if proposed is None:
        return {} if _is_signing_off(state) else {"outcome": None}
    if proposed.action is ActionType.OPT_OUT:
        return _opt_out_update(state)
    if proposed.action not in BRAND_GATED_ACTIONS:
        closed = proposed.action is ActionType.CLOSE_POLITELY
        return {
            "outcome": Outcome(action=proposed.action, success=True),
            "status": "resolved" if closed else "in_progress",
        }
    if execute is None:
        logger.info("mock action %s for %s", proposed.action.value, state["conversation_id"])
        return _done(state, proposed.action, MOCK_DETAIL)

    try:
        result = await execute(state["awb"], state["conversation_id"], proposed)
        confirmed, error = result.confirmed, result.error
    except Exception as exc:  # e.g. MongoDB is down: the action cannot be called done
        logger.warning("tool_call failed: %s", type(exc).__name__)
        confirmed, error = False, type(exc).__name__
    if confirmed:
        return _done(state, proposed.action, "confirmed")
    if error == "pincode_unserviceable":  # the customer can fix this one
        return {
            # The city goes too if we filled it in: the next pincode may be elsewhere.
            "entities": state["entities"].model_copy(
                update={"pincode": None}
                | ({"city": None} if _is_filled_city(state, state["entities"]) else {})
            ),
            "validation_result": ValidationResult(is_valid=False, errors=[error]),
            "missing_fields": ["pincode"],
            "outcome": None,
        }
    return {
        "outcome": Outcome(action=proposed.action, success=False, detail=error or "unconfirmed"),
        "status": "escalated",
        "human_takeover": True,
        "last_error": f"tool_call:{error or 'unconfirmed'}",
    }


def _is_sendable(reply: Any, language: Language) -> bool:
    if not isinstance(reply, str) or not reply.strip() or "[REDACTED" in reply or "[ADDRESS" in reply:
        return False
    expected = language if language in (Language.HI, Language.TA) else None
    return _script_language(reply) is expected and guard_outbound_reply(reply)[0]


def _ignores_missing(state: AgentState, reply: Any) -> bool:
    """Return True when the reply claims success, or skips the wrong pincode, while details are missing."""
    missing = state.get("missing_fields")
    if not missing:
        return False
    claims = isinstance(reply, str) and bool(_CLAIM_RE.search(reply))
    if _sent_wrong_pincode(state):
        return claims or not isinstance(reply, str) or not _SIX_RE.search(reply)
    return claims and not (_ASK_RE.search(reply) and any(_FIELD_RES[field].search(reply) for field in missing))


def _clarification(state: AgentState, language: Language) -> str:
    """Ask for the missing details in fixed words."""
    fields = ", ".join(_FIELD_NAMES[language][field] for field in state["missing_fields"])
    ask = _ASK_REPLIES[language].format(fields=fields)
    return f"{_WRONG_PINCODE_REPLIES[language]} {ask}" if _sent_wrong_pincode(state) else ask


async def reply_generator(state: AgentState, llm: LLMCallable = openai_llm) -> AgentState:
    """Write a guarded reply in the customer's language. An opt-out already has its last message."""
    if state["opted_out"]:
        return {}
    language, error = _reply_language(state), state.get("last_error")
    outcome = state.get("outcome")
    if outcome and not outcome.success:
        content = UNCONFIRMED_REPLIES[language]
        return {"messages": [*state["messages"], {"role": "assistant", "content": content}]}
    if state["awaiting_confirmation"] and (pending := state.get("pending_action")):
        # Fixed text, also after an LLM error: a later "yes" must always follow a read-back.
        content = build_confirmation_message(
            language, pending, address_done=outcome is not None, contact_change=state["contact_change"]
        )
        return {"messages": [*state["messages"], {"role": "assistant", "content": content}]}
    if _is_handing_over(state):
        content = CONTACT_CHANGE_REPLIES[language]
        return {"messages": [*state["messages"], {"role": "assistant", "content": content}]}
    if _is_signing_off(state):
        return {"messages": [*state["messages"], {"role": "assistant", "content": SIGN_OFF_REPLIES[language]}]}
    reply: Any = None
    if not error:
        prompt = build_reply_prompt(state["brand_config"], language, _reply_task(state))
        history: ChatMessages = [
            ("human" if m["role"] == "customer" else "ai", _mask_history(state, m["content"]))
            for m in state["messages"][-HISTORY_LIMIT:]
            if m["role"] != "system"
        ]
        try:
            reply = await _call_llm(llm, [("system", prompt), *history], None)
        except LLMConfigError:
            raise
        except Exception as exc:
            logger.warning("reply_generator failed: %s", type(exc).__name__)
            error = f"reply_generator:{type(exc).__name__}"
    if _ignores_missing(state, reply):
        content = _clarification(state, language)
    else:
        content = reply.strip() if _is_sendable(reply, language) else FALLBACK_REPLIES[language]
    return {
        "messages": [*state["messages"], {"role": "assistant", "content": content}],
        "last_error": error,
    }


async def persist_state(state: AgentState, save: SaveFn | None = None) -> AgentState:
    """Save a JSON-safe snapshot. Without `save`, the caller keeps the returned state."""
    if save:
        await save(state["conversation_id"], STATE_ADAPTER.dump_python(state, mode="json"))
    return {}


def route_after_persist(state: AgentState) -> str:
    return "sync_opt_out" if state["opted_out"] else END


async def sync_opt_out(state: AgentState, execute: ExecuteFn | None = None) -> AgentState:
    """Tell the TMS about an opt-out, after it is saved here so a TMS failure cannot lose it.

    Runs again on later messages: a success is served from cache, a failure is retried.
    """
    if execute:
        try:
            proposed = ProposedAction(action=ActionType.OPT_OUT)
            await execute(state["awb"], state["conversation_id"], proposed)
        except Exception as exc:
            logger.warning("sync_opt_out failed: %s", type(exc).__name__)
    return {}
