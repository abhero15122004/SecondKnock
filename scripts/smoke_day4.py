"""Day 4 smoke test against real services: MongoDB, Redis, the TMS sandbox and OpenAI.

Start the API first (one worker), then run from the repository root:

    backend\\.venv\\Scripts\\python.exe scripts\\smoke_day4.py

It creates its own test shipments with POST /v1/sandbox/ndr and changes only those.
OpenAI usage is about 16 short calls: the read-back and the customer's yes need no extraction. No keys are printed.
"""

import asyncio
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT / "backend")  # settings read ../.env from here
sys.path.insert(0, str(ROOT / "backend"))
sys.stdout.reconfigure(encoding="utf-8")  # Hindi and Tamil on a Windows console

import httpx  # noqa: E402
from pymongo import AsyncMongoClient  # noqa: E402

from app.agent.prompts import FALLBACK_REPLIES  # noqa: E402
from app.agent.safety import IST  # noqa: E402
from app.agent.schemas import Language  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.integrations.tms.client import TMSClient  # noqa: E402

SANDBOX_HOST = "d2fx6o52qv8n2b.cloudfront.net"
TURN_TIMEOUT_SECONDS = 180

YES = {"en": "Yes, correct", "hi": "हाँ, सही है", "hinglish": "Haan sahi hai", "ta": "ஆம், சரி"}
# (first message without a time slot, second message with one), for tomorrow and the day after.
SCRIPTS = {
    "en": (("Please deliver it tomorrow", "Please deliver it the day after tomorrow"), "In the evening"),
    "hi": (("कृपया कल डिलीवर कर दीजिए", "कृपया परसों डिलीवर कर दीजिए"), "शाम को"),
    "hinglish": (("Kal delivery kar dena please", "Parso delivery kar dena please"), "Shaam ko theek rahega"),
    "ta": (("நாளை டெலிவரி செய்யுங்கள்", "நாளை மறுநாள் டெலிவரி செய்யுங்கள்"), "மாலை நேரம் சரி"),
}
SCRIPT_PATTERNS = {"hi": r"[\u0900-\u097f]", "ta": r"[\u0b80-\u0bff]"}


class Report:
    def __init__(self) -> None:
        self.failed = 0

    def check(self, name: str, passed: object, detail: object = "") -> bool:
        self.failed += not passed
        print(f"  {'PASS' if passed else 'FAIL'}  {name}{f'  ({detail})' if detail != '' else ''}")
        return bool(passed)


def find_awb(body: object) -> str | None:
    """Find the awb anywhere in a response, because its shape is not documented."""
    if isinstance(body, dict):
        if body.get("awb"):
            return str(body["awb"])
        body = list(body.values())
    return next((awb for item in body if (awb := find_awb(item))), None) if isinstance(body, list) else None


def in_language(text: str, language: str) -> bool:
    found = {code for code, pattern in SCRIPT_PATTERNS.items() if re.search(pattern, text)}
    return found == ({language} & SCRIPT_PATTERNS.keys())


async def run_turn(http: httpx.AsyncClient, awb: str, text: str) -> dict:
    response = await http.post(f"/api/chat/{awb}/message", json={"content": text})
    response.raise_for_status()
    deadline = time.monotonic() + TURN_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        history = (await http.get(f"/api/chat/{awb}/history")).raise_for_status().json()
        if history["turn_status"] != "processing":
            return history
        await asyncio.sleep(1.5)
    raise TimeoutError(f"no answer within {TURN_TIMEOUT_SECONDS} seconds")


async def wait_for_reminder(database, conversation_id: str) -> dict | None:
    """The reminder is scheduled just after the reply becomes visible."""
    for _ in range(10):
        if reminder := await database["reminders"].find_one({"conversation_id": conversation_id}):
            return reminder
        await asyncio.sleep(1)
    return None


async def check_language(report: Report, http, database, tms, language: str) -> None:
    print(f"\n[{language}]")
    seeded = await tms.request(
        "POST",
        "/v1/sandbox/ndr",
        json_body={"reason_code": "CUSTOMER_UNAVAILABLE", "language": language, "customer_name": "Smoke Test"},
    )
    awb = find_awb(seeded)
    if not report.check("sandbox NDR created", awb, awb or "no awb in the response"):
        return

    today = datetime.now(IST)
    offset = 2 if (today + timedelta(days=1)).weekday() == 6 else 1  # Sundays are not allowed
    expected = (today + timedelta(days=offset)).date().isoformat()
    openings, slot_message = SCRIPTS[language]

    first = await run_turn(http, awb, openings[offset - 1])
    if not report.check("first turn finished", not first["turn_error"], first["turn_error"] or "ok"):
        return
    reply = first["messages"][-1]
    print(f"        reply: {reply['content']}")
    fallbacks = set(FALLBACK_REPLIES.values())
    report.check("intent extracted", first["extracted"]["intent"] == "reschedule", first["extracted"]["intent"])
    entities = first["extracted"]["entities"] or {}
    report.check("date extracted", entities.get("date") == expected, entities.get("date"))
    report.check("language detected", first["messages"][0]["language"] == language, first["messages"][0]["language"])
    report.check("reply is in the right script", in_language(reply["content"], language))
    report.check("reply was written by the LLM", reply["role"] == "agent" and reply["content"] not in fallbacks)
    reminder = await wait_for_reminder(database, first["conversation_id"])
    scheduled = reminder and reminder["status"] == "scheduled"
    report.check("reminder scheduled", scheduled, "ok" if scheduled else "is Redis running?")

    second = await run_turn(http, awb, slot_message)
    read_back = second["messages"][-1]["content"]
    print(f"        reply: {read_back}")
    shown_date = "-".join(reversed(expected.split("-")))
    report.check("details are read back in the right script", shown_date in read_back and in_language(read_back, language))
    early = await database["tms_operations"].count_documents({"awb": awb})
    report.check("nothing is written before the yes", early == 0 and not second["extracted"]["outcome"], early)

    third = await run_turn(http, awb, YES[language])
    print(f"        reply: {third['messages'][-1]['content']}")
    outcome = third["extracted"]["outcome"] or {}
    report.check("reattempt confirmed", outcome.get("action") == "reattempt" and outcome.get("success"), outcome)
    report.check("last reply is in the right script", in_language(third["messages"][-1]["content"], language))
    reminder = await database["reminders"].find_one({"conversation_id": first["conversation_id"]})
    if reminder:
        report.check("reminder cancelled", reminder["status"] == "cancelled", reminder["status"])
    written = await database["tms_operations"].count_documents({"awb": awb})
    report.check("exactly one TMS write", written == 1, written)
    operation = await database["tms_operations"].find_one({"awb": awb, "operation_type": "reattempt"}) or {}
    report.check("TMS write recorded as SUCCEEDED", operation.get("status") == "SUCCEEDED", operation.get("status"))
    shipment = str(await tms.get_shipment(awb))
    report.check("TMS shows the new date and slot", expected in shipment and "evening" in shipment.lower())
    stages = [entry["stage"] async for entry in database["shipment_timeline"].find({"awb": awb})]
    report.check("timeline is complete", {"contacted", "extracted", "op_attempted", "verified", "closed"} <= set(stages))


async def run(http: httpx.AsyncClient, database, tms: TMSClient) -> int:
    """Run every check and return the number of failures."""
    report = Report()
    print("[services]")
    health = (await http.get("/health")).json()
    ready = report.check("API and MongoDB", health["database"]["connected"])
    report.check("Redis", health["redis"]["connected"])
    ready &= report.check("TMS configured", health["integrations"]["tms_configured"])
    if not ready:
        return report.failed

    print("\n[sync]")
    response = await http.post("/api/ops/sync-ndr", params={"max_pages": 1}, timeout=TURN_TIMEOUT_SECONDS)
    if report.check("NDR sync", response.status_code == 200, response.json()):
        result = response.json()
        report.check("events have an AWB", result["fetched"] and not result["invalid"])
        event = await database["ndr_events"].find_one({"source": "tms_poll"})
        entry = event and await database["shipment_timeline"].find_one({"awb": event["awb"], "stage": "ndr_received"})
        report.check("ndr_received is on the timeline", entry)
    indexes = (await database["tms_operations"].index_information()).values()
    unique = any(i.get("unique") and [k for k, _ in i["key"]] == ["idempotency_key"] for i in indexes)
    report.check("tms_operations.idempotency_key is unique", unique)

    for language in (item.value for item in Language):
        try:
            await check_language(report, http, database, tms, language)
        except Exception as exc:  # keep going, so one run shows every problem
            report.check(f"{language} conversation", False, f"{type(exc).__name__}: {exc}")
    return report.failed


async def main() -> int:
    settings = get_settings()
    if urlparse(settings.tms_base_url).hostname != SANDBOX_HOST:
        print(f"Stopped: TMS_BASE_URL is not the sandbox ({SANDBOX_HOST}).")
        return 1
    base_url = os.environ.get("SMOKE_API_URL", f"http://127.0.0.1:{settings.backend_port}")
    headers = {"X-API-Key": settings.app_api_key} if settings.app_api_key else {}
    tms = TMSClient.from_settings(settings)
    try:
        async with (
            httpx.AsyncClient(base_url=base_url, headers=headers, timeout=30) as http,
            AsyncMongoClient(settings.mongodb_uri, serverSelectionTimeoutMS=5000) as mongo,
        ):
            failed = await run(http, mongo[settings.mongodb_database], tms)
    except httpx.ConnectError:
        print(f"Stopped: the API is not running at {base_url}.")
        return 1
    finally:
        await tms.close()
    print(f"\n{'ALL CHECKS PASSED' if not failed else f'{failed} CHECK(S) FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
