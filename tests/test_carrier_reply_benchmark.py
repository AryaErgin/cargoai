import json
import shutil

import pytest

from evaluation.evaluate_carrier_reply import DATA, evaluate, main


def test_reference_matches_all_synthetic_annotations():
    result = evaluate(DATA / "recorded" / "reference")
    assert result["case_count"] == 16
    assert all(result[metric] == 1 for metric in ("line_precision", "line_recall", "reply_field_accuracy",
                                                  "declined_accuracy", "expected_issue_agreement"))
    assert result["hallucinated_amounts"] == 0


def test_fabricated_amount_and_wrong_reply_field_reduce_scores(tmp_path):
    outputs = tmp_path / "corrupted"
    shutil.copytree(DATA / "recorded" / "reference", outputs)
    path = next(outputs.glob("01-*.json"))
    corrupted = json.loads(path.read_text(encoding="utf-8"))
    corrupted["lines"][0]["amount_text"] = "9999999"
    corrupted["transit_days_max"] = 90
    path.write_text(json.dumps(corrupted), encoding="utf-8")
    result = evaluate(outputs)
    assert all(result[k] < 1 for k in ("line_precision", "line_recall", "reply_field_accuracy", "expected_issue_agreement"))
    assert result["hallucinated_amounts"] == 1
    assert "EVIDENCE_NOT_FOUND" in result["cases"][path.stem]["issue_codes"]


@pytest.mark.parametrize("key", [None, "offline-test-placeholder"])
def test_live_requires_explicit_key(monkeypatch, key):
    if key is None:
        monkeypatch.delenv("OPENAI_API_KEY")
    else:
        monkeypatch.setenv("OPENAI_API_KEY", key)
    with pytest.raises(SystemExit) as error:
        main(["--live", "--record", "never-created"])
    assert error.value.code == 2
