"""Unit tests for the dataset analysis script including malformed JSONL handling."""

import json
from pathlib import Path
import sys

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from analyze_datasets import run_analysis  # noqa: E402


def test_analyze_datasets_handles_malformed_lines_and_masks_pii(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    analysis_dir = tmp_path / "analysis"
    raw_dir.mkdir(parents=True)

    ndr_lines = [
        json.dumps(
            {
                "ndr_id": "NDR1",
                "awb": "AWB1",
                "brand": "TestBrand",
                "reason_code": "ADDRESS_ISSUE",
                "attempt_no": 1,
                "attempted_at": "2026-12-12T10:00:00Z",
                "payment_mode": "COD",
                "cod_amount": 500,
                "customer": {"name": "Secret Name", "phone": "9876543210", "preferred_language": "en"},
                "address": {"line1": "Secret Street 42", "city": "Delhi", "pincode": "110001"},
                "items": [{"sku": "SKU1", "qty": 1}],
            }
        ),
        "{not valid json",
        "[]",
        "",
    ]
    (raw_dir / "ndr_events.jsonl").write_text("\n".join(ndr_lines) + "\n", encoding="utf-8")

    conv_lines = [
        json.dumps(
            {
                "conversation_id": "C1",
                "reason_code": "ADDRESS_ISSUE",
                "language": "en",
                "city": "Delhi",
                "brand": "TestBrand",
                "customer_turns": ["My secret address is 42 Park Rd"],
                "gold": {"action": "address_update", "pincode": "110001"},
            }
        ),
        "{broken json line",
    ]
    (raw_dir / "sample_conversations.jsonl").write_text("\n".join(conv_lines) + "\n", encoding="utf-8")

    results = run_analysis(raw_dir, analysis_dir)

    assert results["ndr_summary"]["valid_records"] == 1
    assert results["ndr_summary"]["malformed_records"] == 3
    assert results["conversation_summary"]["total_conversations"] == 1
    assert results["conversation_summary"]["malformed_records"] == 1

    # Ensure all 5 report artifacts are created and contain zero PII strings
    expected_files = [
        "ndr_summary.json",
        "conversation_summary.json",
        "dataset_quality_report.json",
        "ndr_reason_distribution.csv",
        "conversation_outcome_distribution.csv",
    ]
    for filename in expected_files:
        content = (analysis_dir / filename).read_text(encoding="utf-8")
        assert "Secret Name" not in content
        assert "9876543210" not in content
        assert "Secret Street 42" not in content
        assert "My secret address" not in content
