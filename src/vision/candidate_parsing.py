"""Tolerant, per-field parsing of vision model output into DocumentFinancialCandidates.

The JSON schema given to constrained decoding cannot express every rule in the Pydantic models
(e.g. "a value needs a page number and evidence"). Validating the whole document at once meant
one imperfect field discarded every other candidate. Here each figure is validated on its own;
an invalid figure is dropped (reported by name only) and the rest are kept. Candidates stay
unverified: a reviewer still confirms every figure against the original document.
"""

import json
import re
from typing import Any

from pydantic import ValidationError

from src.common.schemas import (
    DocumentFinancialCandidates,
    DocumentIdentityEvidence,
    FinancialFigureCandidate,
    SignedFinancialFigureCandidate,
)

FIGURE_FIELDS: dict[str, type[FinancialFigureCandidate]] = {
    "monthly_income": FinancialFigureCandidate,
    "monthly_liabilities": FinancialFigureCandidate,
    "liquid_reserves": FinancialFigureCandidate,
    "collateral_value": FinancialFigureCandidate,
    "annual_operating_income": SignedFinancialFigureCandidate,
    "annual_debt_service": FinancialFigureCandidate,
}

_AMOUNT = re.compile(r"^-?\d+(\.\d+)?$")


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


def decoding_schema() -> dict[str, Any]:
    """JSON schema used to constrain the model's output (not the API schema).

    Live, Qwen2-VL returned correct amounts with `evidence: null`, which the candidate rules reject.
    Here `evidence` is a required string and comes BEFORE `value`, so the model must first copy
    the source text and then extract the number from it. An absent figure gets "" and a null value.
    """
    figure = {
        "type": "object",
        "properties": {
            "evidence": {"type": "string", "maxLength": 200},
            "value": _nullable({"type": "number"}),
            "currency": _nullable({"type": "string", "maxLength": 12}),
            "period": _nullable({"type": "string", "maxLength": 24}),
            "page_number": _nullable({"type": "integer", "minimum": 1}),
            "confidence": _nullable({"type": "number", "minimum": 0, "maximum": 1}),
        },
        "required": ["evidence", "value", "currency", "period", "page_number", "confidence"],
        "additionalProperties": False,
    }
    properties: dict[str, Any] = {
        "document_type": _nullable({"type": "string", "maxLength": 100}),
        "document_date": _nullable({"type": "string", "maxLength": 50}),
        "identity": {
            "type": "object",
            "properties": {
                "applicant_name": _nullable({"type": "string", "maxLength": 200}),
                "pan": _nullable({"type": "string", "maxLength": 20}),
                "date_of_birth": _nullable({"type": "string", "maxLength": 32}),
                "pin_code": _nullable({"type": "string", "maxLength": 12}),
                "address_state": _nullable({"type": "string", "maxLength": 100}),
                "registered_entity_name": _nullable({"type": "string", "maxLength": 200}),
            },
            "required": [
                "applicant_name", "pan", "date_of_birth", "pin_code",
                "address_state", "registered_entity_name",
            ],
            "additionalProperties": False,
        },
    }
    properties.update({name: figure for name in FIGURE_FIELDS})
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _coerce_amount(value: Any) -> Any:
    """Accept '95,000', 'INR 1,00,000.00' or '₹ 5000' as numbers; leave anything else alone."""
    if not isinstance(value, str):
        return value
    cleaned = re.sub(r"(?i)inr|rs\.?|usd|[₹$,\s]", "", value)
    return float(cleaned) if _AMOUNT.match(cleaned) else value


def _coerce_confidence(value: Any) -> float | None:
    """Confidence is an uncalibrated hint that never drives a decision: repair or discard it."""
    try:
        number = float(str(value).strip().rstrip("%")) if value is not None else None
    except ValueError:
        return None
    if number is None or number < 0:
        return None
    if number > 1:
        number = number / 100 if number <= 100 else None  # "95" or "95%" means 0.95
    return number


def _coerce_page(value: Any, page_count: int) -> int | None:
    try:
        page = int(str(value).strip()) if value is not None else None
    except ValueError:
        page = None
    if page_count == 1 and (page is None or page < 1):
        return 1  # a single-page upload has only one possible page
    if page == 0:
        return 1 if page_count >= 1 else None  # 0-based answer for the first page
    return page


def _short_text(value: Any, max_length: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:max_length] or None


def parse_candidates(
    text: str, page_count: int
) -> tuple[DocumentFinancialCandidates, list[dict[str, str]]]:
    """Returns the candidates plus one entry per dropped figure: its name, the failing
    sub-field and the error type (never the extracted value or evidence text).

    Raises ValueError only when the output is not a JSON object at all.
    """
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise ValueError("Vision output was not valid JSON.") from None
    if not isinstance(data, dict):
        raise ValueError("Vision output was not a JSON object.")

    figures: dict[str, FinancialFigureCandidate] = {}
    dropped: list[dict[str, str]] = []
    identity_data = data.get("identity")
    identity: DocumentIdentityEvidence
    if isinstance(identity_data, dict):
        identity_fields = {
            key: _short_text(identity_data.get(key), limit)
            for key, limit in (
                ("applicant_name", 200),
                ("pan", 20),
                ("date_of_birth", 32),
                ("pin_code", 12),
                ("address_state", 100),
                ("registered_entity_name", 200),
            )
        }
        try:
            identity = DocumentIdentityEvidence.model_validate(identity_fields)
        except ValidationError as exc:
            first = exc.errors(include_input=False)[0]
            dropped.append({
                "field": "identity",
                "part": ".".join(str(part) for part in first["loc"]),
                "error": first["type"],
            })
            identity = DocumentIdentityEvidence()
    else:
        identity = DocumentIdentityEvidence()
        if identity_data is not None:
            dropped.append({"field": "identity", "part": "", "error": "not_an_object"})

    for name, model in FIGURE_FIELDS.items():
        raw = data.get(name)
        if raw is None:
            figures[name] = model()
            continue
        if not isinstance(raw, dict):
            figures[name] = model()
            dropped.append({"field": name, "part": "", "error": "not_an_object"})
            continue
        candidate = dict(raw)
        candidate["value"] = _coerce_amount(candidate.get("value"))
        candidate["confidence"] = _coerce_confidence(candidate.get("confidence"))
        if candidate.get("value") is not None or candidate.get("page_number") is not None:
            candidate["page_number"] = _coerce_page(candidate.get("page_number"), page_count)
        for key, limit in (("evidence", 500), ("currency", 12), ("period", 24)):
            if key in candidate:
                candidate[key] = _short_text(candidate[key], limit)
        if candidate.get("value") is None:
            # Nothing to keep; don't fail a figure the model left empty.
            figures[name] = model()
            continue
        try:
            figure = model.model_validate(candidate)
        except ValidationError as exc:
            first = exc.errors(include_input=False)[0]
            part = ".".join(str(p) for p in first["loc"]) or "value"
            if part == "value" and first["type"] == "value_error" and not candidate.get("evidence"):
                part = "evidence"  # the model-level rule: a value needs evidence and a page
            figures[name] = model()
            dropped.append({"field": name, "part": part, "error": first["type"]})
            continue
        if figure.page_number is not None and figure.page_number > page_count:
            figures[name] = model()
            dropped.append({"field": name, "part": "page_number", "error": "outside_upload"})
            continue
        figures[name] = figure

    candidates = DocumentFinancialCandidates.model_validate({
        "document_type": _short_text(data.get("document_type"), 100),
        "document_date": _short_text(data.get("document_date"), 50),
        "identity": identity.model_dump(),
        **{name: figure.model_dump() for name, figure in figures.items()},
    })
    return candidates, dropped
