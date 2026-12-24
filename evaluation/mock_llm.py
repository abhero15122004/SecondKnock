"""Keyword-based stand-in for the LLM, to test the evaluation pipeline without OpenAI.

It reads only what the real model would get (masked text) and never the gold labels. Its
rules were written after looking at the sample conversations, so its scores say nothing
about how well a real model understands customers.
"""

import re
from typing import Any

from app.agent.nodes import Extraction

_YES = r"^\W*(?:yes|haan|हाँ|ஆம்)[^.]{0,12}\W*$"
_INTENTS = (
    ("other", _YES),
    ("abuse", r"idiot|worst company|bekaar|pagal|बेकार|பயனற்ற"),
    ("not_ordered", r"never ordered|order hi nahi|ऑर्डर नहीं किया|ஆர்டர் செய்யவில்லை"),
    ("refusal", r"don't want|nahi chahiye|नहीं चाहिए|இனி வேண்டாம்"),
    ("address_correction", r"address|ghar ka number|house no|पता गलत|முகவரி"),
    ("prepaid", r"upi|online|ऑनलाइन|ஆன்லைனில்"),
    ("reschedule", r"tomorrow|\bkal\b|parso|कल|परसों|நாளை"),
)
_DAY_2 = r"day after tomorrow|parso|परसों|நாளை மறுநாள்"
_DAY_1 = r"tomorrow|\bkal\b|कल|நாளை"
_SLOTS = (
    ("morning", r"morning|subah|सुबह|காலை"),
    ("afternoon", r"afternoon|dopahar|दोपहर|மதியம்"),
    ("evening", r"evening|shaam|शाम|மாலை"),
)
_INTRO = r"^.*?(?:it is|full address:|hai\.|tha\.|है।|தவறு\.)\s*"
_ADDRESS = (
    r"^(?P<line>.+?),\s*(?:near|landmark)\s+(?P<mark>[^,]+),\s*(?:pincode|pin)?\s*(?P<pin>\d+)",
    r"^(?P<line>.+),\s*(?P<mark>[^,]+?)\s+(?:ke paas|के पास|அருகில்),\s*\S+\s+(?P<pin>\d+)",
)
_HINGLISH = r"\b(?:hai|haan|nahi|karo|kar|bhej|bhejo|tha|jao|lo|khao|kaun|batao|do|lunga|kyun|theek)\b"
_REPLIES = {
    "hi": "धन्यवाद, हमने आपकी बात नोट कर ली है।",
    "ta": "நன்றி, உங்கள் கோரிக்கையைப் பதிவு செய்துள்ளோம்.",
    "Hinglish": "Shukriya, aapki request note kar li hai.",
    "English": "Thank you, your request is noted.",
}


def _language(text: str) -> str:
    if re.search(r"[\u0900-\u097f]", text):
        return "hi"
    if re.search(r"[\u0b80-\u0bff]", text):
        return "ta"
    return "hinglish" if re.search(_HINGLISH, text, re.I) else "en"


def _extract(text: str) -> Extraction:
    lowered = text.lower()
    intent = next((name for name, pattern in _INTENTS if re.search(pattern, lowered)), "other")
    entities: dict[str, Any] = {}
    if intent == "reschedule":
        entities["day_offset"] = 2 if re.search(_DAY_2, lowered) else 1
        entities["slot"] = next((slot for slot, pattern in _SLOTS if re.search(pattern, lowered)), None)
    if intent == "address_correction":
        body = re.sub(_INTRO, "", text, count=1, flags=re.I)
        if match := next((m for p in _ADDRESS if (m := re.search(p, body, re.I))), None):
            entities = {
                "address_line1": match["line"], "landmark": match["mark"], "pincode": match["pin"]
            }
    elif pincode := re.search(r"(?<!\d)\d{6}(?!\d)", text):
        entities["pincode"] = pincode.group()
    return Extraction(language=_language(text), intent=intent, entities=entities)


async def mock_llm(messages: list[tuple[str, str]], schema: Any = None) -> Any:
    if schema is not None:
        return _extract(messages[-1][1])
    prompt = messages[0][1]
    key = "hi" if "Devanagari script only" in prompt else "ta" if "Tamil script" in prompt else None
    return _REPLIES[key or ("Hinglish" if "in Hinglish" in prompt else "English")]
