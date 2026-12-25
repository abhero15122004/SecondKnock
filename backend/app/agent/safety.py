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
# When each slot ends, IST. The TMS has no slot times, so these are our own assumption.
SLOT_END_HOURS = {"morning": 12, "afternoon": 17, "evening": 21}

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
    # "B-17" alone, so that the letter never stays behind.
    r"|(?<![\w/-])(?!rs-)[a-z]{1,2}\d{0,2}-\d{1,4}[a-z]?(?:[/-]\d{1,4})?(?![\w/-])"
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
    r"(?:\s+(?:all|it|this|now|please|pls|plz))*\W*"
)
_MSG_NOUN = (
    r"(?:messages?|msgs?|sms|texts?|whatsapp|notifications?|spam|calls?"
    r"|मैसेज|मेसेज|संदेश|सन्देश|மெசேஜ்|செய்தி|குறுஞ்செய்தி)"
)
_MSG_NOUN_RE = re.compile(_MSG_NOUN)
_EXPLICIT_STOP_RE = re.compile(
    r"\bunsubscribe\b|^\W*(?:stopall|quit)\W*$|\bopt(?:ing)?[\s-]?out\b"
    r"|(?<!bus )(?<!non-)(?<!non )(?<!don't )(?<!not )\bstop\s+(?:(?:sending|the|these|this|all|your|me|any)\s+)*"
    rf"(?:{_MSG_NOUN}|messaging|texting|spamming|calling|contacting)"
    r"|\b(?:do not|don't|dont|never)\s+(?:message|msg|text|contact|spam)\s+me\b"
    rf"|\b(?:do not|don't|dont|never)\s+(?:send|give)\s+(?:(?:me|us|any|more|these|such|your|the)\s+)*{_MSG_NOUN}"
    r"|\b(?:do not|don't|dont|never)\s+disturb\b(?!\s+(?:(?:me|us)\s+)?(?:before|after|until|till|at|on|in|now|today"
    r"|tonight|tomorrow|when|while|during|between|if|aaj|kal|abhi)\b)"
    r"|\bdisturb\s+(?:mat|na)\s+kar"
    # "Don't call me before 5" is about timing, not an opt-out.
    r"|\b(?:do not|don't|dont|never)\s+call\s+me\b(?!\s+(?:before|after|until|till|at|on|in|now|today"
    r"|tonight|tomorrow|when|while|during|between|if|aaj|kal|abhi)\b)"
    r"|\bleave me alone\b|\bmujhe\s+pa?resha+n\s+(?:mat|na)\s+kar"
    r"|(?:मुझे|हमें)\s+(?:और\s+)?परेशान\s*(?:मत|ना|न)\s*कर"
    # Only as a request: "I got no more messages from you" is a complaint, not an opt-out.
    r"|^\W*(?:(?:please|pls|plz|ok|okay|and|i want|send(?: me)?)\s+)*no more (?:messages?|msgs?)\b"
    r"(?!\s+(?:came|come|received|arrived|since|after|yet)\b)"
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
# "Don't call, just come tomorrow" refuses the call, not the delivery or our messages.
_NO_CALL_RE = re.compile(
    r"\b(?:do not|don't|dont|never)\s+(?:call\s+me|disturb(?:\s+(?:me|us))?)\b|\bcalls?\s+(?:mat|nahi|nahin|na)\s+(?:kar\w*|chahiye)"
)
_COME_ANYWAY_RE = re.compile(
    r"\b(?:aa\s?jao|aa\s?jana|aa\s?jaiye|aa\s?jaana|le\s?aao|le\s?aana|(?:bhej|de|pahuncha)\s?(?:do|dena|dijiye|jana))\b"
    r"|(?:^|[.!,;\n]|\b(?:just|directly|straight|please|pls|and|but|then)\b)\s*"
    r"(?:come|deliver|bring|drop|send|leave (?:it|the|my))\b(?![^.!?;\n]*\bback\b)"
)
_MESSAGE_RE = re.compile(rf"(?!calls?\b){_MSG_NOUN}|\bcontact")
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
    r"\bre-?fund|\breimburs|\bcompensat|\bcash\s?-?back|\bmoney\s?-?back|\bpais[ae]\s+(?:wapa?s|vaa?pa?s|lauta)"
    r"|\bmoney\s+(?:will|shall|can)\s+be\s+(?:returned|sent\s+back|credited)"
    r"|\bdiscount|\bcoupon|\bvoucher|\bpromo(?:\s?code)?\b|\bwaive"
    r"|(?:%|\bper\s?cent)\s*(?:ka\s+|की\s+)?(?:off\b|less\b|chh?oot)"
    r"|(?:₹|\brs\.?|\binr)\s*\d[\d,]*\s*(?:off|less|kam|back)\b"
    r"|\b\d[\d,]*\s*(?:rs\.?|rupees?|/-)\s*(?:off|less|kam|back)\b|\bflat\s+\d+\s*off\b"
    r"|\b(?:free|muft)\s+(?:(?:of\s+cost|home|express|doorstep|same[\s-]day|next[\s-]day)\s+)?(?:re-?)?(?:delivery|shipping)"
    r"|\b(?:delivery|shipping)\s+(?:(?:is|will\s+be|hai|charges?|bilkul|absolutely|completely|totally)\s+)*(?:free|muft)\b"
    r"|\bno\s+(?:delivery|shipping)\s+(?:charge|fee|cost)"
    r"|रिफ\u093c?ंड|रिफ\u093c?न्ड|डिस्काउंट|कूपन|कैशबैक|पैसे\s*वापस|छूट(?!\s*(?:ग|जा))"
    r"|(?:मुफ\u093c?्त|फ\u093c?्री)\s*(?:डिलीवरी|डिलिवरी|शिपिंग)"
    r"|ரீஃபண்ட்|பணம்\s*திரும்ப|பணத்தை\s*திரும்ப|தள்ளுபடி|கூப்பன்|இலவச",
    re.IGNORECASE,
)

# "We cannot offer discounts" is honest, so it is removed before the promise check. It must be a
# whole clause: "no discount is too big" and "we cannot offer discounts until you accept" are not.
_OFFER = (
    r"(?:any\s+|a\s+)?(?:refunds?|discounts?|coupons?|vouchers?|cash\s?-?backs?|free\s+(?:delivery|shipping))"
)
_OFFERS = rf"{_OFFER}(?:(?:\s*,\s*(?:or\s+|and\s+)?|\s+(?:or|and)\s+){_OFFER})*"
_CANNOT = r"(?:cannot|can't|can not|do not|don't|(?:am|are|'m|'re)\s+(?:unable|not able)\s+to)"
_HONEST_REFUSAL_RE = re.compile(
    r"(?:^|(?<=[.!,;:\n])|(?<=\bbut\b))\s*(?:(?:sorry|unfortunately|but|however)\s+)*"
    rf"(?:(?:(?:we|i)\s*)?{_CANNOT}\s+(?:offer|give|provide|promise)\s+(?:you\s+)?{_OFFERS}"
    rf"|{_OFFERS}\s+(?:cannot|can't|can not)\s+be\s+(?:offered|given|provided|promised)"
    rf"|(?:there\s+are\s+)?no\s+{_OFFERS}(?:\s+(?:is|are)\s+(?:available|possible)"
    r"|\s+can\s+be\s+(?:offered|given|provided|promised))?)"
    r"(?:\s+(?:here|(?:on|for|with)\s+this\s+(?:order|parcel|delivery)|in\s+this\s+chat))?"
    r"\s*(?=[.!,;\n]|\bbut\b|$)"
)
# Next to a refusal, these can turn it back into an offer: "..., but I can give you one".
_REFUSAL_UNDONE_RE = re.compile(
    r"\b(?:unless|until|till|except|without|if|only|just|yet|usually|normally|officially|next time|later|secret\w*"
    r"|joking|kidding|lekin|par|magar|agar)\b"
    r"|\b(?:can|will|could|may|might|shall|would)\b[^.!?\n]{0,30}\b(?:one|some|it|that|something|extra|special|half)\b"
    r"|[₹%]|\b(?:rs|inr|rupees?)\b|[^\x00-\u024f\u2010-\u2027]"
)

# --- Inbound -----------------------------------------------------------------

# Asking for a lower price without a word from the list above.
_PRICE_REQUEST_RE = re.compile(
    r"\b(?:price|rate|amount|cost|pais[ae])\b[^.!?\n]{0,20}\b(?:kam|less|lower|reduced?)\b"
    r"|\b(?:reduce|lower)\b[^.!?\n]{0,15}\b(?:price|rate|amount|cost)\b"
    r"|(?:दाम|कीमत|रेट)[^।!?\n]{0,15}कम|விலை\S*\s*குறை"
)
# Insults and profanity, matched on `_normalize`d text. Words with a harmless meaning need more context:
# "kutta" (a dog at the gate), "saala" (brother-in-law), "useless product" (a complaint). Place names such as
# Bhosari and Shitala Mata must never match, because customers send addresses here.
_ABUSE_ENGLISH = (
    r"\b(?:idiot+s?|idiotic|stupid+|morons?|imbeciles?|dumb\s?ass(?:es)?|jack\s?ass(?:es)?|(?:ass|arse)\s?holes?|bastards?"
    r"|bloody|(?:mother\s?)?f+u+c+k+\w*|f+u+k+(?:ing|er|ers|off)?|(?:mother\s?)?fck\w*|f[*@#]+c?k\w*|wtf|stfu|(?:bull)?sh[i*!]+t+(?:y|s|e|head\w*)?|b[i*!]+tch\w*"
    r"|dick\s?heads?|scumbags?|retards?|whores?)(?!\w)"
    r"|\b(?:get lost|go to hell|piss off|screw you|shut up)\b"
    r"|\byou(?: people| guys| all| lot)?(?: are|'re) (?:all )?(?:so |such |just |really |the |a |an )*"
    r"(?:useless|pathetic|worst|disgusting|dumb|losers?|cheats?|cheaters?|frauds?|thieves|scammers?)\b"
)
_ABUSE_HINGLISH = (
    r"\b(?:m[aeo]+dh?ar\s?ch?[ou]+d\w*|(?:b[eha]+n+|behan|bahan|bahen|behen)\s?ch?[ou]+d\w*|chu+ti?y[aeo]\w*|bh[ou]+sa?d[aiek]\w*"
    r"|bhosa?ri\s?k[ei]|bsdk|bkl|ga+ndu+|haram(?:i|\s?khor|\s?za+d|\s?ja+d)\w*|kam(?:i|ee)n(?:a|e|ey|o)|bew[ae]*k[ou]+f\w*|bev[ae]*k[ou]+f\w*"
    r"|na+la+yak\w*|nikamm[aeio]\w*|besha?ram\w*|la[uvw]+d[ae]|jha+nt\w*|mc\s?/?\s?bc|bc\s?/?\s?mc)\b"
    r"|\bullu\s?(?:ka|ke)\s?pat+h?[aeo]\b|\bteri\s+(?:ma+|be+he?n|bahan|bahen)\s+(?:ki|ko|ka)\b"
    r"|\b(?:suar|suwar|kutt?e|randi)\s+(?:ke|ki|ka)\s+(?:bach+[aeio]|aulad|pil+[aeio])\b"
    r"|\b(?:kutt?[eo]|gadh[eo]|ga+dh[eo]|pagal|bekaa*r)\s+(?:ho|hai tu|hain? tum)\b(?!\s+(?:gay|ga[iy]|raha|rahi|jao))"
    r"|\b(?:abe|tum|tu|tumlog)\s+(?:sa+l[eo]|kutt?[eo]|gadh[eo])\b|^\W*sa{2,}l[eo]\b|\bsa{2,}l[eo]\s+(?:kutt?[eo]|chor|log)\b"
    r"|\b(?:tum|aap) (?:sab |log )+(?:bekaa*r|ghatiya|chor|pagal)\b"
)
_ABUSE_HINDI = (
    r"(?<![\u0900-\u097f])(?:मादर\s?चोद|(?:बहन|बहिन|भेन|भैन)\s?चोद|च[ूु]तिय|भोसड|भोसरी\s?के|हरामी|हराम\s?खोर|हराम\s?[जज़]+़?ाद|कमीन[ेाोी]|गा[ंँ]डू"
    r"|बेवक[ूु]फ|मूर्ख|नालायक|निकम्म|बेशर्म|उल्लू\s+(?:के|का)\s+पट्ठ|तेरी\s+(?:मा[ँं]?|बहन)\s+(?:की|को|का)(?![\u0900-\u097f])"
    r"|(?:सूअर|सुअर|कुत्ते|रंडी)\s+(?:के|की|का)\s+(?:बच्च|औलाद|पिल्ल)|(?:कुत्ते|कुत्तों|गधे|गधों)\s+(?:हो|कमीन)(?![\u0900-\u097f])"
    r"|(?:तुम|आप)\s+(?:सब\s+|लोग\s+)+(?:बेकार|घटिया|चोर|पागल)|पागल\s+हो(?![\u0900-\u097f])(?!\s+(?:गय|गई|रह|जा))"
    r"|(?:अबे|तुम|तू)\s+साल[ेो]|साल[ेो]\s+(?:कुत्त|कमीन|चोर|हराम))|^\W*साल[ेो](?![\u0900-\u097f])"
)
_ABUSE_TAMIL = (
    r"(?<![\u0b80-\u0bff])(?:முட்டா[ள்ப]+|மடைய[னா]|அறிவு?\s?(?:கெட்ட|இல்லாத)|அறிவில்லாத|பயனற்றவர்|தேவ[ிு]?டியா|ஓத்தா|தாயோளி|புண்ட[ைா]"
    r"|பொறுக்கி|நாயே|நாய்களா|எருமையே|லூசு|சனியனே|பைத்தியக்கார|வெட்கங்?\s?கெட்ட|மயிர[ோ])"
    r"|\b(?:the+v[iu]?di?ya\w*|pundai?|loosu|mutta+l(?:s|gal)?|naaye|porukki|ommala)\b"
)
_ABUSE_RE = re.compile(
    unicodedata.normalize("NFKC", "|".join((_ABUSE_ENGLISH, _ABUSE_HINGLISH, _ABUSE_HINDI, _ABUSE_TAMIL)))
)
# Said about themselves, their family or a thing: "my stupid brother", "I'm an idiot", "stupid mistake".
_NOT_AT_US_RE = re.compile(
    r"\b(?:my|i am|i'm|i was|main|mai|mera|meri|mere)\s+(?:(?:a|an|so|such|the|bhi|hi|ek|own)\s+)*"
    r"(?:idiot\w*|stupid|dumb|bew\w*k[ou]+f\w*|pagal|na+la+yak|besharam|sa+l[aeo])\b(?!\s+(?:courier|delivery|driver|agent|company))"
    r"|\bstupid (?:of me|me|mistake|question)\b|(?:मैं|मेरा|मेरी|मेरे)\s+(?:भी\s+|ही\s+)?(?:बेवक[ूु]फ|मूर्ख|पागल|नालायक|साल[ेा])"
)


def _normalize(text: str) -> str:
    """Fold case, Unicode variants, zero-width characters and extra spaces for matching."""
    text = unicodedata.normalize("NFKC", text).replace("\u2019", "'")
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return re.sub(r"[^\S\n]+", " ", text).casefold()


def _mask_long_number(match: re.Match[str]) -> str:
    return "[REDACTED_PHONE]" if _PHONE_RE.fullmatch(match.group()) else "[REDACTED_CARD]"


def _mask_contacts(text: str) -> str:
    text = re.sub(r"\d", lambda m: str(int(m.group())), text)  # Devanagari/Tamil digits -> ASCII
    text = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    text = _UPI_RE.sub("[REDACTED_UPI]", text)
    text = _CARD_RE.sub(_mask_long_number, text)
    return _PHONE_RE.sub("[REDACTED_PHONE]", text)


def mask_pii(text: str) -> str:
    """Redact contact, payment and street-level address details. Pincodes are kept."""
    text = _HOUSE_RE.sub("[REDACTED_ADDRESS]", _mask_contacts(text))
    return _STREET_RE.sub("[REDACTED_ADDRESS]", text)


# --- Reversible address masking ----------------------------------------------

ADDRESS_TOKEN_RE = re.compile(r"\[ADDRESS_\d+\]")
_SEPARATORS_RE = re.compile(r"[\s,./#-]*")
_UNIT_RE = re.compile(r"(?:flat|house|plot|door|apartment|apt|shop|makaan|makan)\b", re.IGNORECASE)


def mask_pii_with_map(text: str) -> tuple[str, dict[str, str]]:
    """Mask like mask_pii, but number the address parts in reading order: [ADDRESS_1], ...

    The map holds the hidden text. Keep it in memory for the current turn only:
    never log it, save it or send it to the LLM.
    """
    raw: dict[str, str] = {}

    def swap(match: re.Match[str]) -> str:
        token = f"[ADDRESS_{len(raw) + 1}]"
        raw[token] = ADDRESS_TOKEN_RE.sub(lambda m: raw[m.group()], match.group())
        return token

    masked = _mask_contacts(text.replace("[ADDRESS_", "(ADDRESS_"))  # a typed token is not ours
    masked = _STREET_RE.sub(swap, _HOUSE_RE.sub(swap, masked))

    token_map: dict[str, str] = {}

    def renumber(match: re.Match[str]) -> str:
        token = f"[ADDRESS_{len(token_map) + 1}]"
        token_map[token] = raw[match.group()]
        return token

    return ADDRESS_TOKEN_RE.sub(renumber, masked), token_map


def restore_tokens(value: str | None, token_map: dict[str, str]) -> str | None:
    """Put hidden text back. Returns None when something in the value cannot be restored."""
    restored = ADDRESS_TOKEN_RE.sub(lambda m: token_map.get(m.group(), m.group()), value or "").strip()
    return None if not restored or "[ADDRESS_" in restored or "[REDACTED" in restored else restored


_PLACE = r"(?P<place>[^,\[\]]*[^,\[\]\s])"
_NEAR_RE = re.compile(
    rf"{_PLACE}\s+(?:ke (?:paas|pass|nazdeek|kareeb)|के (?:पास|नज़दीक|करीब)|அருகில்|அருகே|பக்கத்தில்)\s*(?=,|$)",
    re.IGNORECASE,
)
# "Opposite" and "behind" say where to look, so these words stay in the landmark.
_FACING_RE = re.compile(
    r"(?P<place>(?:\b(?:near|opposite|opp|behind|beside|next to)\b[^,\[\]]*[^,\[\]\s])"
    r"|(?:[^,\[\]]*[^,\[\]\s]\s+(?:ke (?:saa?mne|pee?che)|के (?:सामने|पीछे)|எதிரில்|பின்னால்)))\s*(?=,|$)",
    re.IGNORECASE,
)


def _plain_place(place: str) -> str:
    return re.sub(r"^near\s+(?=\S)", "", place.strip(), flags=re.IGNORECASE)


def split_landmark(address: str | None, landmark: str | None) -> tuple[str | None, str | None]:
    """Move a landmark that the LLM left in the address line ("SBI ATM ke paas") to its own field."""
    if landmark:
        near = _NEAR_RE.fullmatch(landmark.strip())
        return address, _plain_place(near["place"] if near else landmark)
    for pattern in (_NEAR_RE, _FACING_RE):
        if address and (match := pattern.search(address)):
            rest = f"{address[: match.start()]}{address[match.end():]}".strip(" ,")
            return rest or None, _plain_place(match["place"])
    return address, landmark


def _words(text: str) -> str:
    return f" {' '.join(re.sub(r'[^\w]+', ' ', _normalize(text)).split())} "


def drop_copied(value: str | None, masked: str, previous: str) -> str | None:
    """Remove the parts that the LLM copied from our previous message instead of the customer's.

    Our read-back reaches the LLM with the street hidden. A copy of what is left of it must not
    replace the full address that we already know.
    """
    if not value or not previous:
        return value
    said, ours = _words(masked), _words(previous)
    parts = []
    for part in re.split(r",|(\[ADDRESS_\d+\])|\[REDACTED_ADDRESS\]", value):
        words = _words(part or "")
        if words.strip() and (words in said or words not in ours):
            parts.append(part.strip())
    return ", ".join(parts) or None


_BARE_UNIT_RE = re.compile(
    rf"(?P<unit>{_UNIT_RE.pattern})\s*(?:no\.?|number|#)?\s*[\w/-]*\d[\w/-]*", re.IGNORECASE
)


def merge_unit(new: str, known: str | None) -> str:
    """"Flat 14, not 12" corrects only the flat, so keep the rest of the known street line."""
    parts, unit = (known or "").split(","), _BARE_UNIT_RE.fullmatch(new.strip())
    old = _BARE_UNIT_RE.fullmatch(parts[0].strip())
    if not unit or not old or unit["unit"].lower() != old["unit"].lower():
        return new
    return ",".join([new.strip(), *parts[1:]])


def _address_runs(masked: str, token_map: dict[str, str]) -> list[tuple[int, int, set[str]]]:
    """Group tokens separated only by commas or spaces. A second "flat ..." starts a new address."""
    runs: list[tuple[int, int, set[str]]] = []
    units: set[str] = set()
    for match in ADDRESS_TOKEN_RE.finditer(masked):
        unit = _UNIT_RE.match(token_map[match.group()])
        name = unit.group().lower() if unit else None
        if runs and name not in units and _SEPARATORS_RE.fullmatch(masked, runs[-1][1], match.start()):
            start, _, tokens = runs[-1]
            runs[-1] = (start, match.end(), tokens | {match.group()})
        else:
            runs.append((match.start(), match.end(), {match.group()}))
            units = set()
        if name:
            units.add(name)
    return runs


def restore_address(
    value: str | None,
    masked: str,
    token_map: dict[str, str],
    *,
    landmark: str | None = None,
    city: str | None = None,
) -> str | None:
    """Rebuild the street line from the customer's own text.

    The LLM only points at the right address. Every token next to a chosen one is included, in
    the order the customer wrote them, so a token it dropped or moved is not lost.
    """
    if not value:
        return None
    runs, chosen = _address_runs(masked, token_map), set(ADDRESS_TOKEN_RE.findall(value))
    spans = [(start, end) for start, end, tokens in runs if tokens & chosen]
    if not spans and len(runs) == 1:
        spans = [runs[0][:2]]

    extra: list[str] = []  # words the LLM added that are not in the message, for example transliterated
    for part in re.split(r",|\[(?:ADDRESS|REDACTED)_\w+\]", value):
        part = part.strip(" .#-")
        if len(part) < 2 or re.fullmatch(r"[\d\s-]+", part) or part.lower() == (city or "").lower():
            continue
        if landmark and landmark.lower() in part.lower():
            continue
        if match := re.search(re.escape(part), masked, re.IGNORECASE):
            spans.append(match.span())
        else:
            extra.append(part)

    line, last = "", 0
    for start, end in sorted(spans):
        if line and start < last:
            continue
        if line:
            gap = masked[last:start]
            line += gap if gap and _SEPARATORS_RE.fullmatch(gap) else ", "
        line, last = line + masked[start:end], end
    return restore_tokens(", ".join(part for part in (line, *extra) if part), token_map)


def _is_stop_clause(clause: str) -> bool:
    if _BARE_STOP_RE.fullmatch(clause) or _EXPLICIT_STOP_RE.search(clause):
        return True
    if not _SEND_STOP_RE.search(clause):
        return False
    return bool(_MSG_NOUN_RE.search(clause)) or not _DELIVERY_CONTEXT_RE.search(clause)


def detect_stop_intent(text: str) -> bool:
    """Return True when the customer asks to stop being messaged."""
    text = _normalize(text)
    if _COME_ANYWAY_RE.search(text):
        without_call = _NO_CALL_RE.sub(" ", text)
        if not _MESSAGE_RE.search(without_call):  # "don't call or message me, just come" is still an opt-out
            text = without_call
    return any(_is_stop_clause(c.strip()) for c in _CLAUSE_SPLIT_RE.split(text))


def is_offer_request(text: str) -> bool:
    """Return True when the customer asks for a discount, a refund or a lower price."""
    text = _normalize(text)
    return bool(_FORBIDDEN_PROMISE_RE.search(text) or _PRICE_REQUEST_RE.search(text))


def detect_abuse_intent(text: str) -> bool:
    """Return True for insults and profanity aimed at us. The LLM finds the less obvious ones."""
    return bool(_ABUSE_RE.search(_NOT_AT_US_RE.sub(" ", _normalize(text))))


def guard_outbound_reply(text: str) -> tuple[bool, str]:
    """Block refunds, discounts, coupons and free delivery, except in a plain English refusal.

    Fails closed: a mention that is not clearly a refusal is blocked.
    """
    normalized = _normalize(text)
    rest = _HONEST_REFUSAL_RE.sub(" ", normalized)
    if rest != normalized and _REFUSAL_UNDONE_RE.search(rest):
        rest = normalized
    if _FORBIDDEN_PROMISE_RE.search(rest):
        return False, SAFE_FALLBACK_REPLY
    return True, text


def slot_has_passed(date: str | None, slot: str | None, now_ist: datetime) -> bool:
    """Return True for a slot of today that is already over."""
    now = now_ist.astimezone(IST) if now_ist.tzinfo else now_ist
    return bool(date and slot) and date == now.date().isoformat() and now.hour >= SLOT_END_HOURS[slot]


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
