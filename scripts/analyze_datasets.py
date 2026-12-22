"""Programmatic dataset discovery and quality analysis for Dellivery NDR Rescue.

Reads `ndr_events.jsonl` and `sample_conversations.jsonl`, handles malformed
JSONL lines gracefully, computes schema-aware statistics, and writes JSON/CSV
reports under `datasets/analysis/`.

IMPORTANT: Never prints or persists customer PII (names, phone numbers, street
addresses, or raw message text) in console output or generated reports.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RAW_DIR = PROJECT_ROOT / "datasets" / "raw"
DEFAULT_ANALYSIS_DIR = PROJECT_ROOT / "datasets" / "analysis"


def _load_jsonl(path: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Read a JSONL file, separating valid dict records from malformed lines."""
    valid_records: List[Dict[str, Any]] = []
    malformed_lines: List[Dict[str, Any]] = []

    if not path.exists():
        raise FileNotFoundError(f"Dataset file not found: {path}")

    with path.open("r", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                malformed_lines.append({"line": line_no, "error": "empty_line"})
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                malformed_lines.append(
                    {"line": line_no, "error": f"JSONDecodeError: {exc.msg}"}
                )
                continue

            if not isinstance(parsed, dict):
                malformed_lines.append(
                    {
                        "line": line_no,
                        "error": f"expected_json_object_got_{type(parsed).__name__}",
                    }
                )
                continue

            valid_records.append(parsed)

    return valid_records, malformed_lines


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    if isinstance(value, (list, dict)) and len(value) == 0:
        return True
    return False


def _record_fingerprint(record: Dict[str, Any]) -> str:
    """Hash canonical JSON to detect exact duplicate records without storing PII."""
    canonical = json.dumps(record, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def analyze_ndr_events(path: Path) -> Dict[str, Any]:
    """Analyze `ndr_events.jsonl` without exposing customer PII."""
    records, malformed = _load_jsonl(path)

    awbs: List[str] = []
    ndr_ids: List[str] = []
    brands: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    payment_modes: Counter[str] = Counter()
    attempts: Counter[str] = Counter()
    languages: Counter[str] = Counter()
    timestamps: List[str] = []
    seen_hashes: set[str] = set()
    exact_duplicates = 0

    important_fields = [
        "ndr_id",
        "awb",
        "brand",
        "reason_code",
        "courier_remark",
        "attempt_no",
        "attempted_at",
        "payment_mode",
        "cod_amount",
        "customer.name",
        "customer.phone",
        "customer.preferred_language",
        "address.line1",
        "address.city",
        "address.pincode",
        "items",
    ]
    missing_counts: Counter[str] = Counter({field: 0 for field in important_fields})

    for rec in records:
        fp = _record_fingerprint(rec)
        if fp in seen_hashes:
            exact_duplicates += 1
        else:
            seen_hashes.add(fp)

        ndr_id = rec.get("ndr_id")
        if not _is_missing(ndr_id):
            ndr_ids.append(str(ndr_id))

        awb = rec.get("awb")
        if not _is_missing(awb):
            awbs.append(str(awb))

        brand = rec.get("brand")
        brands[str(brand) if not _is_missing(brand) else "__MISSING__"] += 1

        reason = rec.get("reason_code")
        reasons[str(reason) if not _is_missing(reason) else "__MISSING__"] += 1

        pmode = rec.get("payment_mode")
        payment_modes[str(pmode) if not _is_missing(pmode) else "__MISSING__"] += 1

        attempt_no = rec.get("attempt_no")
        attempts[str(attempt_no) if attempt_no is not None else "__MISSING__"] += 1

        customer = rec.get("customer") if isinstance(rec.get("customer"), dict) else {}
        lang = customer.get("preferred_language")
        languages[str(lang) if not _is_missing(lang) else "__NULL_OR_MISSING__"] += 1

        attempted_at = rec.get("attempted_at")
        if isinstance(attempted_at, str) and attempted_at.strip():
            timestamps.append(attempted_at.strip())

        address = rec.get("address") if isinstance(rec.get("address"), dict) else {}
        field_values = {
            "ndr_id": rec.get("ndr_id"),
            "awb": rec.get("awb"),
            "brand": rec.get("brand"),
            "reason_code": rec.get("reason_code"),
            "courier_remark": rec.get("courier_remark"),
            "attempt_no": rec.get("attempt_no"),
            "attempted_at": rec.get("attempted_at"),
            "payment_mode": rec.get("payment_mode"),
            "cod_amount": rec.get("cod_amount"),
            "customer.name": customer.get("name"),
            "customer.phone": customer.get("phone"),
            "customer.preferred_language": customer.get("preferred_language"),
            "address.line1": address.get("line1"),
            "address.city": address.get("city"),
            "address.pincode": address.get("pincode"),
            "items": rec.get("items"),
        }
        for field_name, value in field_values.items():
            if _is_missing(value):
                missing_counts[field_name] += 1

    unique_awbs = len(set(awbs))
    unique_ndr_ids = len(set(ndr_ids))

    return {
        "source_file": path.name,
        "total_lines": len(records) + len(malformed),
        "valid_records": len(records),
        "malformed_records": len(malformed),
        "malformed_details": malformed,
        "unique_awb_count": unique_awbs,
        "duplicate_awb_count": len(awbs) - unique_awbs,
        "unique_ndr_id_count": unique_ndr_ids,
        "duplicate_ndr_id_count": len(ndr_ids) - unique_ndr_ids,
        "exact_duplicate_records": exact_duplicates,
        "brand_count": len([k for k in brands if k != "__MISSING__"]),
        "brand_distribution": dict(brands.most_common()),
        "ndr_reason_distribution": dict(reasons.most_common()),
        "payment_mode_distribution": dict(payment_modes.most_common()),
        "attempt_no_distribution": dict(
            sorted(attempts.items(), key=lambda kv: kv[0])
        ),
        "customer_language_distribution": dict(languages.most_common()),
        "missing_field_counts": dict(missing_counts),
        "date_range": {
            "min_attempted_at": min(timestamps) if timestamps else None,
            "max_attempted_at": max(timestamps) if timestamps else None,
            "timestamp_count": len(timestamps),
        },
    }


def analyze_sample_conversations(path: Path) -> Dict[str, Any]:
    """Analyze `sample_conversations.jsonl` without exposing customer PII or text."""
    records, malformed = _load_jsonl(path)

    conv_ids: List[str] = []
    languages: Counter[str] = Counter()
    gold_outcomes: Counter[str] = Counter()
    brands: Counter[str] = Counter()
    reason_codes: Counter[str] = Counter()
    turn_counts: Counter[str] = Counter()
    gold_keys_by_action: Dict[str, set[str]] = {}
    empty_customer_turns_count = 0
    seen_hashes: set[str] = set()
    exact_duplicates = 0

    required_fields = [
        "conversation_id",
        "reason_code",
        "language",
        "city",
        "brand",
        "customer_turns",
        "gold",
        "gold.action",
    ]
    missing_counts: Counter[str] = Counter({field: 0 for field in required_fields})

    for rec in records:
        fp = _record_fingerprint(rec)
        if fp in seen_hashes:
            exact_duplicates += 1
        else:
            seen_hashes.add(fp)

        conv_id = rec.get("conversation_id")
        if not _is_missing(conv_id):
            conv_ids.append(str(conv_id))

        lang = rec.get("language")
        languages[str(lang) if not _is_missing(lang) else "__MISSING__"] += 1

        brand = rec.get("brand")
        brands[str(brand) if not _is_missing(brand) else "__MISSING__"] += 1

        reason = rec.get("reason_code")
        reason_codes[str(reason) if not _is_missing(reason) else "__MISSING__"] += 1

        turns = rec.get("customer_turns")
        if isinstance(turns, list):
            turn_counts[str(len(turns))] += 1
            if len(turns) == 0:
                empty_customer_turns_count += 1
        else:
            turn_counts["__NON_LIST__"] += 1

        gold = rec.get("gold") if isinstance(rec.get("gold"), dict) else {}
        action = gold.get("action")
        action_key = str(action) if not _is_missing(action) else "__MISSING__"
        gold_outcomes[action_key] += 1
        gold_keys_by_action.setdefault(action_key, set()).update(gold.keys())

        field_values = {
            "conversation_id": rec.get("conversation_id"),
            "reason_code": rec.get("reason_code"),
            "language": rec.get("language"),
            "city": rec.get("city"),
            "brand": rec.get("brand"),
            "customer_turns": None if turns is None else "present",
            "gold": rec.get("gold"),
            "gold.action": action,
        }
        for field_name, value in field_values.items():
            if _is_missing(value):
                missing_counts[field_name] += 1

    unique_conv_ids = len(set(conv_ids))

    return {
        "source_file": path.name,
        "total_lines": len(records) + len(malformed),
        "total_conversations": len(records),
        "malformed_records": len(malformed),
        "malformed_details": malformed,
        "unique_conversation_id_count": unique_conv_ids,
        "duplicate_conversation_id_count": len(conv_ids) - unique_conv_ids,
        "exact_duplicate_records": exact_duplicates,
        "language_distribution": dict(languages.most_common()),
        "gold_outcome_distribution": dict(gold_outcomes.most_common()),
        "brand_count": len([k for k in brands if k != "__MISSING__"]),
        "brand_distribution": dict(brands.most_common()),
        "reason_code_distribution": dict(reason_codes.most_common()),
        "message_structure_summary": {
            "turn_field_name": "customer_turns",
            "turn_count_distribution": dict(
                sorted(turn_counts.items(), key=lambda kv: kv[0])
            ),
            "zero_turn_conversations": empty_customer_turns_count,
            "gold_schema_keys_by_action": {
                k: sorted(v) for k, v in sorted(gold_keys_by_action.items())
            },
        },
        "missing_field_counts": dict(missing_counts),
    }


def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)


def _write_distribution_csv(
    path: Path,
    header: Tuple[str, str],
    distribution: Dict[str, int],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for key, count in distribution.items():
            writer.writerow([key, count])


def run_analysis(raw_dir: Path, analysis_dir: Path) -> Dict[str, Any]:
    """Execute full dataset analysis and write JSON/CSV artifacts."""
    ndr_summary = analyze_ndr_events(raw_dir / "ndr_events.jsonl")
    conv_summary = analyze_sample_conversations(raw_dir / "sample_conversations.jsonl")

    quality_report = {
        "pii_redaction_policy": (
            "No customer names, phone numbers, street addresses, or message "
            "contents are included in this report."
        ),
        "ndr_events": {
            "total_lines": ndr_summary["total_lines"],
            "valid_records": ndr_summary["valid_records"],
            "malformed_records": ndr_summary["malformed_records"],
            "malformed_details": ndr_summary["malformed_details"],
            "duplicate_awb_count": ndr_summary["duplicate_awb_count"],
            "duplicate_ndr_id_count": ndr_summary["duplicate_ndr_id_count"],
            "exact_duplicate_records": ndr_summary["exact_duplicate_records"],
            "missing_field_counts": ndr_summary["missing_field_counts"],
        },
        "sample_conversations": {
            "total_lines": conv_summary["total_lines"],
            "valid_records": conv_summary["total_conversations"],
            "malformed_records": conv_summary["malformed_records"],
            "malformed_details": conv_summary["malformed_details"],
            "duplicate_conversation_id_count": conv_summary[
                "duplicate_conversation_id_count"
            ],
            "exact_duplicate_records": conv_summary["exact_duplicate_records"],
            "missing_field_counts": conv_summary["missing_field_counts"],
        },
    }

    _write_json(analysis_dir / "ndr_summary.json", ndr_summary)
    _write_json(analysis_dir / "conversation_summary.json", conv_summary)
    _write_json(analysis_dir / "dataset_quality_report.json", quality_report)
    _write_distribution_csv(
        analysis_dir / "ndr_reason_distribution.csv",
        ("reason_code", "count"),
        ndr_summary["ndr_reason_distribution"],
    )
    _write_distribution_csv(
        analysis_dir / "conversation_outcome_distribution.csv",
        ("gold_action", "count"),
        conv_summary["gold_outcome_distribution"],
    )

    return {
        "ndr_summary": ndr_summary,
        "conversation_summary": conv_summary,
        "quality_report": quality_report,
    }


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Analyze Dellivery NDR Rescue JSONL datasets without exposing PII."
    )
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--analysis-dir", type=Path, default=DEFAULT_ANALYSIS_DIR)
    args = parser.parse_args(list(argv) if argv is not None else None)

    results = run_analysis(args.raw_dir, args.analysis_dir)
    ndr = results["ndr_summary"]
    conv = results["conversation_summary"]

    print("=== Dellivery NDR Rescue Dataset Summary (PII-free) ===")
    print(
        f"NDR events: {ndr['valid_records']} valid / {ndr['malformed_records']} malformed | "
        f"unique AWBs={ndr['unique_awb_count']} | unique ndr_id={ndr['unique_ndr_id_count']} | "
        f"brands={ndr['brand_count']}"
    )
    print(f"NDR date range: {ndr['date_range']['min_attempted_at']} .. {ndr['date_range']['max_attempted_at']}")
    print(
        f"Sample conversations: {conv['total_conversations']} valid / {conv['malformed_records']} malformed | "
        f"unique IDs={conv['unique_conversation_id_count']} | brands={conv['brand_count']}"
    )
    print(f"Reports written to: {args.analysis_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
