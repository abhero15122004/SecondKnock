"""Prompt template placeholders for the multilingual NDR rescue agent.

Status: FOUNDATION ONLY.
Important policy guardrails to enforce when prompts are authored:
- Support English, Hindi, Hinglish, and Tamil.
- Never promise refunds, discounts, or free delivery.
- Respect STOP opt-out requests immediately.
- Never include customer phone numbers or street addresses in third-party AI logs.
"""

SYSTEM_PROMPT_PLACEHOLDER: str = ""

LANGUAGE_RESPONSE_GUIDELINES: dict[str, str] = {
    "en": "TODO: Define English response guidelines.",
    "hi": "TODO: Define Hindi (Devanagari) response guidelines.",
    "hinglish": "TODO: Define Hinglish (Roman script) response guidelines.",
    "ta": "TODO: Define Tamil response guidelines.",
}
