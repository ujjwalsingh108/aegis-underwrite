import json

import pytest

from src.vision.candidate_parsing import parse_candidates


def _figure(**kwargs):
    base = {"value": None, "currency": None, "period": None, "confidence": None,
            "page_number": None, "evidence": None}
    return {**base, **kwargs}


def test_valid_output_is_kept():
    out = json.dumps({
        "document_type": "payslip", "document_date": "2026-10-31",
        "monthly_income": _figure(value=95000, currency="INR", page_number=1,
                                  evidence="Net Pay: INR 95,000", confidence=0.9),
    })
    candidates, dropped = parse_candidates(out, page_count=1)
    assert candidates.monthly_income.value == 95000
    assert candidates.document_type == "payslip"
    assert dropped == []


def test_one_bad_figure_no_longer_discards_the_others():
    """Live regression: a single invalid figure made the whole extraction fail."""
    out = json.dumps({
        "monthly_income": _figure(value=95000, page_number=1, evidence="Net Pay: INR 95,000"),
        "liquid_reserves": _figure(value=500000, page_number=None, evidence=None),
    })
    candidates, dropped = parse_candidates(out, page_count=2)
    assert candidates.monthly_income.value == 95000
    assert candidates.liquid_reserves.value is None
    assert dropped == [{"field": "liquid_reserves", "part": "evidence", "error": "value_error"}]


def test_single_page_upload_fills_missing_page_number():
    out = json.dumps({"monthly_income": _figure(value=95000, evidence="Net Pay: INR 95,000")})
    candidates, dropped = parse_candidates(out, page_count=1)
    assert candidates.monthly_income.page_number == 1
    assert dropped == []


@pytest.mark.parametrize("raw, expected", [
    ("95,000", 95000.0), ("INR 1,00,000.00", 100000.0), ("₹ 5000", 5000.0), ("Rs. 12,500", 12500.0),
])
def test_amount_strings_are_coerced(raw, expected):
    out = json.dumps({"monthly_income": _figure(value=raw, page_number=1, evidence="x")})
    candidates, _ = parse_candidates(out, page_count=1)
    assert candidates.monthly_income.value == expected


def test_page_outside_upload_and_negative_amount_are_dropped():
    out = json.dumps({
        "monthly_income": _figure(value=95000, page_number=3, evidence="x"),
        "monthly_liabilities": _figure(value=-10, page_number=1, evidence="x"),
        "annual_operating_income": _figure(value=-250000, page_number=1, evidence="Net loss"),
    })
    candidates, dropped = parse_candidates(out, page_count=1)
    assert {d["field"] for d in dropped} == {"monthly_income", "monthly_liabilities"}
    assert candidates.annual_operating_income.value == -250000  # losses are allowed


@pytest.mark.parametrize("confidence, expected", [
    (0.9, 0.9), (95, 0.95), ("80%", 0.8), ("high", None), (500, None), (-1, None),
])
def test_confidence_is_repaired_instead_of_dropping_the_figure(confidence, expected):
    out = json.dumps({"monthly_income": _figure(value=95000, page_number=1, evidence="x",
                                                confidence=confidence)})
    candidates, dropped = parse_candidates(out, page_count=2)
    assert dropped == []
    assert candidates.monthly_income.value == 95000
    assert candidates.monthly_income.confidence == expected


def test_zero_based_or_text_page_numbers_are_repaired():
    out = json.dumps({
        "monthly_income": _figure(value=1, page_number=0, evidence="x"),
        "liquid_reserves": _figure(value=2, page_number="2", evidence="y"),
    })
    candidates, dropped = parse_candidates(out, page_count=3)
    assert dropped == []
    assert candidates.monthly_income.page_number == 1
    assert candidates.liquid_reserves.page_number == 2


def test_empty_figure_with_partial_metadata_is_not_reported_as_dropped():
    out = json.dumps({"monthly_income": _figure(currency="INR", period="2026-10")})
    candidates, dropped = parse_candidates(out, page_count=1)
    assert dropped == [] and candidates.monthly_income.value is None


def test_non_object_output_raises():
    with pytest.raises(ValueError):
        parse_candidates("not json", page_count=1)
    with pytest.raises(ValueError):
        parse_candidates("[1, 2]", page_count=1)


def test_decoding_schema_requires_evidence_before_value():
    from src.vision.candidate_parsing import FIGURE_FIELDS, decoding_schema

    schema = decoding_schema()
    assert set(FIGURE_FIELDS) <= set(schema["required"])
    assert "identity" in schema["required"]
    assert set(schema["properties"]["identity"]["required"]) == {
        "applicant_name", "pan", "date_of_birth", "pin_code",
        "address_state", "registered_entity_name",
    }
    figure = schema["properties"]["monthly_income"]
    assert list(figure["properties"])[:2] == ["evidence", "value"]
    assert figure["properties"]["evidence"] == {"type": "string", "maxLength": 200}
    assert "evidence" in figure["required"]


def test_absent_figure_with_empty_evidence_is_empty_not_dropped():
    out = json.dumps({"monthly_income": _figure(evidence="", value=None)})
    candidates, dropped = parse_candidates(out, page_count=1)
    assert dropped == [] and candidates.monthly_income.evidence is None
