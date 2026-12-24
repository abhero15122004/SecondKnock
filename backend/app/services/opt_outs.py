"""Customer-wide opt-outs: one STOP covers every shipment with the same phone number.

Only a hash of the phone number is stored. Phone numbers are few enough to be guessed by
trying them all, so treat the hash as private too: it is never logged or returned by the API.
"""

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

from pymongo.asynchronous.database import AsyncDatabase

COLLECTION = "opt_outs"


def customer_key(phone: Any) -> str | None:
    """Return the SHA-256 of a normalized phone number, or None if it is masked or incomplete."""
    text = str(phone or "").strip()
    if not re.fullmatch(r"[+\d\s().-]+", text):
        return None
    digits = "".join(str(int(char)) for char in text if char.isdigit())
    if re.fullmatch(r"(?:0|91|0091)?[6-9]\d{9}", digits):
        digits = "91" + digits[-10:]  # the same Indian number written in different ways
    return hashlib.sha256(digits.encode()).hexdigest() if 10 <= len(digits) <= 15 else None


async def record_opt_out(database: AsyncDatabase, key: str, awb: str) -> None:
    """Remember the customer's STOP. Repeating it changes nothing."""
    await database[COLLECTION].update_one(
        {"_id": key},
        {"$setOnInsert": {"awb": awb, "created_at": datetime.now(timezone.utc)}},
        upsert=True,
    )


async def opt_out_key(database: AsyncDatabase, conversation: dict[str, Any]) -> str | None:
    """Return the customer's key. Isolated (graded) conversations have none."""
    if conversation.get("isolated"):
        return None
    shipment = await database["shipments"].find_one({"awb": conversation.get("awb")})
    return (shipment or {}).get("customer_key")


async def is_customer_opted_out(database: AsyncDatabase, conversation: dict[str, Any]) -> bool:
    """Return True when the customer sent STOP about any shipment."""
    key = await opt_out_key(database, conversation)
    return bool(key and await database[COLLECTION].find_one({"_id": key}))
