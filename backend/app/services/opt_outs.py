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
# Made with POST /v1/sandbox/ndr. The sandbox gives all of them the phone number of its first
# shipment, so that number does not tell who the customer is.
_SANDBOX_AWB_RE = re.compile(r"DLVS[0-9A-F]{8}", re.IGNORECASE)


def is_sandbox_awb(awb: Any) -> bool:
    return bool(_SANDBOX_AWB_RE.fullmatch(str(awb or "").strip()))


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
    """Remember the customer's STOP. Repeating it is safe."""
    if is_sandbox_awb(awb):
        return
    await database[COLLECTION].update_one(
        {"_id": key},
        {"$set": {"awb": awb}, "$setOnInsert": {"created_at": datetime.now(timezone.utc)}},
        upsert=True,
    )


async def opt_out_key(database: AsyncDatabase, conversation: dict[str, Any]) -> str | None:
    """Return the customer's key. Isolated (graded) conversations and sandbox test shipments have none."""
    if conversation.get("isolated") or is_sandbox_awb(conversation.get("awb")):
        return None
    shipment = await database["shipments"].find_one({"awb": conversation.get("awb")})
    return (shipment or {}).get("customer_key")


async def is_customer_opted_out(database: AsyncDatabase, conversation: dict[str, Any]) -> bool:
    """Return True when the customer sent STOP about any shipment."""
    key = await opt_out_key(database, conversation)
    stop = await database[COLLECTION].find_one({"_id": key}) if key else None
    return bool(stop) and not is_sandbox_awb(stop.get("awb"))  # one saved before test shipments were left out
