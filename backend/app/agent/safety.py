"""Deterministic (zero-LLM) safety checks for the NDR rescue agent."""

import re
import unicodedata
from datetime import datetime, timedelta, timezone

from pydantic import TypeAdapter, ValidationError

from app.agent.schemas import IsoDate, ValidationResult
from app.core.logging import _PHONE_RE

IST = timezone(timedelta(hours=5, minutes=30), "IST")
MAX_REATTEMPT_DAYS = 3
SUNDAY = 6

# --- PII ---------------------------------------------------------------------

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_UPI_RE = re.compile(r"[\w.-]{2,}@[A-Za-z][A-Za-z0-9]+")
_CARD_RE = re.compile(
    r"(?<!\d)\+?(?:\d{12,16}|\d{4}(?:[ -]\d{4}){2,3}|\d{4}[ -]\d{6}[ -]\d{4,5})(?!\d)"
)

# Numbers after a house keyword that are really a time, price or discount.
_NOT_HOUSE_NO = r"(?!\d+\s*(?:%|(?:am|pm|baje|off|rs|rupees)\b|बजे|மணி))"
_HOUSE_RE = re.compile(
    r"\b(?:(?:flat|house|plot|door|apartment|apt|room|shop|block|tower|wing|floor|sector|gali|makaan|makan"
    r"|phase|pocket|ward|building|bldg|lane|street|road)"
    r"(?:\s*(?:no|number|num)\b\.?)?|(?:h|d|ghar)\.?\s*(?:no|number)\b\.?)"
    rf"\s*[:#-]?\s*{_NOT_HOUSE_NO}(?:[a-z]{{1,2}}[-\s]?)?\d[\w/-]*"
    r"|\b\d+(?:st|nd|rd|th)\s+(?:floor|main|cross)\b"
    rf"|(?:(?:मकान|फ्लैट|प्लॉट)\s*(?:नंबर|नं\.?|संख्या)?|घर\s*(?:नंबर|नं\.?|संख्या)|வீட்டு\s*எண்|கதவு\s*எண்)"
    rf"\s*[:#-]?\s*{_NOT_HOUSE_NO}\d[\w/-]*",
    re.IGNORECASE,
)

# Words that are never part of a street name, so dates and verbs survive masking.
_STREET_STOPWORDS = (
    "a|an|the|this|that|my|your|our|is|on|in|at|to|by|of|and|or|near|from|off|cross|main|same|which"
    "|please|pls|deliver|send|come|call|address|today|tomorrow|kal|aaj|abhi|parso|mera|meri|ghar|yeh|ye"
    "|monday|tuesday|wednesday|thursday|friday|saturday|sunday|morning|afternoon|evening"
    "|jan|january|feb|february|mar|march|apr|april|may|jun|june|jul|july|aug|august"
    "|sep|sept|september|oct|october|nov|november|dec|december"
    "|day|days|din|baje|hour|hours|ghante|minute|minutes|min|not|no|nahi|mat|haan|yes|ok|okay"
    "|ko|ke|ki|ka|se|par|pe|mein|hai|hoon|parcel|order|delivery"
)
_NAME = rf"(?!(?i:{_STREET_STOPWORDS})\b)"
_PROPER = rf"{_NAME}[A-Z][\w.'-]*"
# A house number such as 108, 12B or 8-2-120, but not a date, time, price or pincode.
_HOUSE_NUMBER = (
    rf"(?<![\w/-])(?i:{_NOT_HOUSE_NO})"
    r"(?!\d{4}[/-]\d{1,2}[/-]\d{1,2}(?!\d)|\d{1,2}[/-]\d{1,2}[/-]\d{4})"
    r"\d{1,5}[A-Za-z]?(?:[/-]\d{1,4}[A-Za-z]?)*(?![\w/-])"
)
_WORD = rf"{_NAME}[A-Za-z][A-Za-z.'-]*"
# Words that name a locality by themselves, and ones that do so only after a house number.
_LOCALITY = r"(?:lines|vihar|enclave|mohalla|chowk|society|extension|residency|heights|bazaa?r)"
_NUMBERED_LOCALITY = (
    r"(?:street|st|road|rd|lane|avenue|marg|gali|nagar|colony|layout|salai|theru|park|gardens?|villas?|market"
    rf"|complex|circle|towers?|apartments?|apts?|{_LOCALITY}"
    r"|\w{2,}(?:nagar|vihar|puram|ganj|gunj|bagh|wadi|palli|pally|halli|pet|gudi))"
)
_STREET_RE = re.compile(
    # Any letter case, after a house number: "108, civil lines", "12 lotus villa", "7 indiranagar".
    rf"{_HOUSE_NUMBER},?\s*(?:{_WORD}\s+){{0,3}}(?i:{_NUMBERED_LOCALITY})\b|"
    # The same after "flat 5", which is already replaced by a [...] token at this point.
    rf"(?:(?<=\]\s)|(?<=\],\s))(?:{_WORD}\s+){{0,3}}(?i:{_NUMBERED_LOCALITY})\b|"
    # "108, old temple area, 400013" and "108, koramangala, bangalore".
    rf"{_HOUSE_NUMBER},\s*(?:{_WORD}\s+){{0,3}}{_WORD}(?=[\s,-]*\d{{6}}\b)|"
    rf"{_HOUSE_NUMBER},\s*{_NAME}[A-Za-z]{{5,}}(?=\s*,\s*{_NAME}[A-Za-z]{{5,}})|"
    rf"\b{_WORD}\s+(?i:{_LOCALITY})\b|"
    # "108, Civil Lines, 400013": house number, then a locality name.
    rf"\b\d{{1,5}}[A-Za-z]?(?:[/-]\d+)?,\s*(?:{_PROPER}(?:\s+{_PROPER}){{1,3}}|{_PROPER}(?=\s*,|\s+\d{{6}}\b))|"
    rf"(?:{_HOUSE_NUMBER},?\s+|\b)"
    rf"(?:{_NAME}[A-Z][\w.'-]*\s+){{0,3}}{_NAME}[A-Za-z][\w.'-]*\s+"
    r"(?i:street|st|road|rd|lane|avenue|marg|gali|nagar|colony|layout|salai|theru)\b"
    r"|[^\s,।]+\s+(?:रोड|गली|मार्ग|सड.{0,2}क|नगर|कॉलोनी|தெரு|சாலை|நகர்)"
)

# --- Opt-out -----------------------------------------------------------------

_CLAUSE_SPLIT_RE = re.compile(r"[.!?,;।\n]+")
_BARE_STOP_RE = re.compile(
    r"\W*(?:(?:please|pls|plz)\s+)?(?:stop|स्टॉप|ஸ்டாப்)"
    r"(?:\s+(?:it|this|now|please|pls|plz))*\W*"
)
_MSG_NOUN = (
    r"(?:messages?|msgs?|sms|texts?|whatsapp|notifications?|spam|calls?"
    r"|मैसेज|मेसेज|संदेश|सन्देश|மெசேஜ்|செய்தி|குறுஞ்செய்தி)"
)
_MSG_NOUN_RE = re.compile(_MSG_NOUN)
_EXPLICIT_STOP_RE = re.compile(
    r"\bunsubscribe\b|\bopt(?:ing)?[\s-]?out\b"
    r"|(?<!bus )(?<!non-)(?<!non )(?<!don't )(?<!not )\bstop\s+(?:(?:sending|the|these|this|all|your|me|any)\s+)*"
    rf"(?:{_MSG_NOUN}|messaging|texting|spamming|calling|contacting)"
    r"|\b(?:do not|don't|dont|never)\s+(?:message|msg|text|contact|spam)\s+me\b"
    r"|\b(?:remove|delete)\s+(?:me\b|my\s+number)"
    rf"|{_MSG_NOUN}\s+(?:mat|nahi|nahin|na)\s+(?:kar|bhej|chahiye)"
    rf"|{_MSG_NOUN}\s*(?:मत|नहीं\s*चाहिए|வேண்டாம்|vendaa?m|venaa?m)"
)
# "Don't send" / "stop it": may also refer to the parcel or to today's attempt.
_SEND_STOP_RE = re.compile(
    r"\bmat\s+bhej|\bbh?ejna\s+band\b|\bband\s+kar"
    r"|मत\s*भेज|(?:बंद|बन्द)\s*कर"
    r"|அனுப்ப\s*வேண்டாம்|அனுப்பாத|நிறுத்து|நிறுத்தவும்"
    r"|\banuppa\s*(?:vendaa?m|venaa?m)|\banuppaa?th|\bniruthu"
)
_DELIVERY_CONTEXT_RE = re.compile(
    r"\b(?:parcel|order|package|saa?maa?n|product|item|delivery|courier"
    r"|aaj|kal|abhi|parso|today|tomorrow|innaikku|naalaikku)\b"
    r"|पार्सल|ऑर्डर|आर्डर|सामान|डिलीवरी|आज|कल|अभी|பார்சல்|ஆர்டர்|டெலிவரி|இன்று|நாளை"
)

# --- Outbound ----------------------------------------------------------------

SAFE_FALLBACK_REPLY = (
    "I can help with rescheduling your delivery or updating your address. "
    "For anything related to payments or offers, please contact the brand's support team."
)
_FORBIDDEN_PROMISE_RE = re.compile(
    r"\bre-?fund|\breimburs|\bcompensat|\bcash\s?-?back|\bmoney\s?-?back|\bpais[ae]\s+(?:wapa?s|vaa?pa?s)"
    r"|\bdiscount|\bcoupon|\bvoucher|\bpromo(?:\s?code)?\b|\bwaive"
    r"|(?:%|\bper\s?cent)\s*(?:ka\s+|की\s+)?(?:off\b|less\b|chh?oot)"
    r"|(?:₹|\brs\.?|\binr)\s*\d[\d,]*\s*off\b|\b\d[\d,]*\s*(?:rs|rupees|/-)\s*off\b|\bflat\s+\d+\s*off\b"
    r"|\b(?:free|muft)\s+(?:(?:of\s+cost|home|express|doorstep|same[\s-]day|next[\s-]day)\s+)?(?:re-?)?(?:delivery|shipping)"
    r"|\b(?:delivery|shipping)\s+(?:(?:is|will\s+be|hai|charges?|bilkul|absolutely|completely|totally)\s+)*(?:free|muft)\b"
    r"|\bno\s+(?:delivery|shipping)\s+(?:charge|fee|cost)"
    r"|रिफ\u093c?ंड|रिफ\u093c?न्ड|डिस्काउंट|कूपन|कैशबैक|पैसे\s*वापस|छूट(?!\s*(?:ग|जा))"
    r"|(?:मुफ\u093c?्त|फ\u093c?्री)\s*(?:डिलीवरी|डिलिवरी|शिपिंग)"
    r"|ரீஃபண்ட்|பணம்\s*திரும்ப|பணத்தை\s*திரும்ப|தள்ளுபடி|கூப்பன்|இலவச",
    re.IGNORECASE,
)


def _normalize(text: str) -> str:
    """Fold case, Unicode variants, zero-width characters and extra spaces for matching."""
    text = unicodedata.normalize("NFKC", text).replace("\u2019", "'")
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return re.sub(r"[^\S\n]+", " ", text).casefold()


def _mask_long_number(match: re.Match[str]) -> str:
    return "[REDACTED_PHONE]" if _PHONE_RE.fullmatch(match.group()) else "[REDACTED_CARD]"


def mask_pii(text: str) -> str:
    """Redact contact, payment and street-level address details. Pincodes are kept."""
    text = re.sub(r"\d", lambda m: str(int(m.group())), text)  # Devanagari/Tamil digits -> ASCII
    text = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    text = _UPI_RE.sub("[REDACTED_UPI]", text)
    text = _CARD_RE.sub(_mask_long_number, text)
    text = _PHONE_RE.sub("[REDACTED_PHONE]", text)
    text = _HOUSE_RE.sub("[REDACTED_ADDRESS]", text)
    return _STREET_RE.sub("[REDACTED_ADDRESS]", text)


def _is_stop_clause(clause: str) -> bool:
    if _BARE_STOP_RE.fullmatch(clause) or _EXPLICIT_STOP_RE.search(clause):
        return True
    if not _SEND_STOP_RE.search(clause):
        return False
    return bool(_MSG_NOUN_RE.search(clause)) or not _DELIVERY_CONTEXT_RE.search(clause)


def detect_stop_intent(text: str) -> bool:
    """Return True when the customer asks to stop being messaged."""
    return any(_is_stop_clause(c.strip()) for c in _CLAUSE_SPLIT_RE.split(_normalize(text)))


def guard_outbound_reply(text: str) -> tuple[bool, str]:
    """Block any mention of refunds, discounts, coupons or free delivery (fails closed)."""
    if _FORBIDDEN_PROMISE_RE.search(_normalize(text)):
        return False, SAFE_FALLBACK_REPLY
    return True, text


def validate_reattempt_date(date_str: str, now_ist: datetime) -> ValidationResult:
    """Allow today to +3 days in IST, excluding Sundays. Naive datetimes are taken as IST."""
    try:
        requested = datetime.fromisoformat(TypeAdapter(IsoDate).validate_python(date_str)).date()
    except ValidationError:
        return ValidationResult(is_valid=False, errors=["invalid_date_format"])

    today = (now_ist.astimezone(IST) if now_ist.tzinfo else now_ist).date()
    errors: list[str] = []
    if requested < today:
        errors.append("date_in_past")
    if requested > today + timedelta(days=MAX_REATTEMPT_DAYS):
        errors.append("date_beyond_window")
    if requested.weekday() == SUNDAY:
        errors.append("sunday_not_allowed")
    return ValidationResult(is_valid=not errors, errors=errors)
