"""Opt-in advisory Gemini Decisions API helpers (v1beta, fail-open).

These helpers never override deterministic validators, budget reservations, or
unreviewed-status flags. When disabled (the default) or when credentials/service
are unavailable, they make zero paid calls or abstain without failing the run.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Mapping, Sequence

from google import genai

from .accounting_policy import default_helper_memory_accounting
from .config import GEMINI_DECISIONS_MODEL
from .gemini_client import (
    _extract_gemini_base_url,
    _extract_gemini_usage,
    _parse_data_url_image,
    _trusted_gemini_billing_scope,
    resolve_gemini_key_with_source,
)
from .openai_client import _active_accountant, _dispatch_limits, _field

DEFAULT_DECISIONS_ABSTAIN_THRESHOLD = 0.70
_DECISIONS_DEFAULT_ACCOUNTING = default_helper_memory_accounting("gemini")


def _decisions_request_hash(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _create_decisions_client(api_key: str) -> Any:
    return genai.Client(
        api_key=api_key,
        http_options={"api_version": "v1beta", "retry_options": {"attempts": 1}},
    )


def _accounted_decision_create(
    *,
    client: Any,
    accountant: Any,
    input_items: Any,
    questions: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
    model: str = GEMINI_DECISIONS_MODEL,
) -> Any:
    active = _active_accountant(accountant or _DECISIONS_DEFAULT_ACCOUNTING)
    purpose, limits = _dispatch_limits(active, provider="gemini", purpose="decisions", model=model)
    billing_scope = _trusted_gemini_billing_scope(client, limits)
    currency = limits.get("currency", "USD")
    if active.hard_budget and billing_scope is None:
        raise ValueError("Hard-budget dispatch requires a verified Gemini Decisions endpoint and scope.")
    base_url = _extract_gemini_base_url(client)
    normalized_questions: dict[str, Mapping[str, Any]] | list[Mapping[str, Any]]
    if isinstance(questions, Mapping):
        normalized_questions = {str(k): dict(v) for k, v in questions.items()}
    else:
        normalized_questions = [dict(v) for v in questions]
    request_hash = _decisions_request_hash(
        {
            "model": model,
            "questions": normalized_questions,
            "input_count": len(input_items) if isinstance(input_items, list) else 1,
        }
    )
    bounds = {**limits, "image_count": 0}
    ticket = active.begin(
        provider="gemini",
        requested_model=model,
        effort="decisions",
        purpose=purpose,
        request_hash=request_hash,
        bounds=bounds,
        attempt=1,
        requested_service_tier="default",
        billing_scope=billing_scope,
        currency=currency,
        route="decisions.create",
        base_url=base_url,
    )
    try:
        response = client.decisions.create(
            model=model,
            input=input_items,
            questions=normalized_questions,
        )
    except Exception as exc:  # noqa: BLE001
        active.finish(
            ticket,
            outcome="failed",
            usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            response_id=None,
            actual_model=model,
            error_code=type(exc).__name__,
            actual_service_tier="default",
            actual_billing_scope=billing_scope,
            currency=currency,
        )
        raise

    usage = _extract_gemini_usage(response)
    if "output_tokens" not in usage and "input_tokens" in usage:
        usage = {**usage, "output_tokens": 0}
    active.finish(
        ticket,
        outcome="succeeded",
        usage=usage,
        response_id=None,
        actual_model=model,
        actual_service_tier="default",
        actual_billing_scope=billing_scope,
        currency=currency,
    )
    return response


def _build_decision_input(
    summary_text: str,
    *,
    image_data_url: str | None = None,
) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = [{"type": "text", "text": str(summary_text or "").strip() or "No summary provided."}]
    if isinstance(image_data_url, str) and image_data_url.strip():
        content.append(_parse_data_url_image(image_data_url.strip()))
    return content


def _extract_decision_answer(response: Any, key: str, fallback_index: int = 0) -> Any:
    answers = _field(response, "answers")
    if isinstance(answers, Mapping):
        # Closed-world keyed lookup only: never fall back positionally on a dict/mapping response.
        return answers.get(key)
    if isinstance(answers, Sequence) and not isinstance(answers, (str, bytes, bytearray)):
        seq = list(answers)
        return seq[fallback_index] if 0 <= fallback_index < len(seq) else None
    return None


def _strict_prob(value: Any, *, low: float = 0.0, high: float = 1.0) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < low or numeric > high:
        return None
    return numeric


def _parse_noul_answer(ans: Any, *, abstain_threshold: float) -> dict[str, Any]:
    if ans is None:
        return {"state": "missing", "noul": None, "confidence": None}
    noul_val = _strict_prob(_field(ans, "noul"), low=0.0, high=1.0)
    conf_val = _strict_prob(_field(ans, "confidence"), low=0.0, high=1.0)
    if noul_val is None or conf_val is None:
        return {"state": "malformed", "noul": None, "confidence": None}
    if conf_val < float(abstain_threshold):
        return {"state": "uncertain", "noul": noul_val, "confidence": conf_val}
    return {
        "state": "ok_positive" if noul_val >= 0.5 else "ok_negative",
        "noul": noul_val,
        "confidence": conf_val,
    }


def _parse_choice_answer(
    ans: Any,
    *,
    allowed_choices: set[str],
    abstain_threshold: float,
) -> dict[str, Any]:
    if ans is None:
        return {"state": "missing", "choice": None, "confidence": None, "probabilities": {}}
    raw_choice = _field(ans, "choice")
    choice = str(raw_choice or "").strip() if isinstance(raw_choice, str) else ""
    conf_val = _strict_prob(_field(ans, "confidence"), low=0.0, high=1.0)
    if not choice or choice not in allowed_choices or conf_val is None:
        return {"state": "malformed", "choice": None, "confidence": None, "probabilities": {}}
    raw_probs = _field(ans, "probabilities")
    probabilities: dict[str, float] = {}
    if isinstance(raw_probs, Mapping):
        for k, v in raw_probs.items():
            k_str = str(k or "").strip()
            p_val = _strict_prob(v, low=0.0, high=1.0)
            if k_str in allowed_choices and p_val is not None:
                probabilities[k_str] = round(p_val, 4)
    state = "uncertain" if conf_val < float(abstain_threshold) else "ok"
    return {
        "state": state,
        "choice": choice,
        "confidence": conf_val,
        "probabilities": probabilities,
    }


def evaluate_page_routing_advisory(
    *,
    signal_summary: Mapping[str, Any],
    enabled: bool = False,
    api_key: str | None = None,
    sdk_client: Any | None = None,
    accountant: Any | None = None,
    abstain_threshold: float = DEFAULT_DECISIONS_ABSTAIN_THRESHOLD,
    model: str = GEMINI_DECISIONS_MODEL,
) -> dict[str, Any]:
    """Optional advisory routing hint over deterministic OCR/image advisor signals."""
    if not enabled:
        return {
            "enabled": False,
            "status": "disabled",
            "model": model,
            "advisory_only": True,
            "overrides_deterministic": False,
            "recommendation": None,
        }
    if sdk_client is None:
        resolved_key, _ = resolve_gemini_key_with_source(api_key, allow_ocr_fallback=True)
        if not resolved_key:
            return {
                "enabled": True,
                "status": "unavailable",
                "reason": "missing_gemini_credentials",
                "model": model,
                "advisory_only": True,
                "overrides_deterministic": False,
                "recommendation": None,
            }
        client = _create_decisions_client(resolved_key)
    else:
        client = sdk_client

    questions = {
        "route": {
            "type": "choice",
            "instructions": (
                "Based on the document signal metrics, choose the safest visual/OCR routing mode for legal translation."
            ),
            "criteria": {
                "text_only": "Clean digital text coverage with low fragmentation; text-only translation is sufficient.",
                "attach_image": "Mixed or complex visual layout where attaching source page images helps layout/context.",
                "api_ocr_recommended": "Low embedded text or scanned content where API OCR fallback should be used.",
            },
        }
    }
    input_items = _build_decision_input(
        f"Deterministic advisor signal summary:\n{json.dumps(dict(signal_summary), sort_keys=True)}"
    )
    try:
        response = _accounted_decision_create(
            client=client,
            accountant=accountant,
            input_items=input_items,
            questions=questions,
            model=model,
        )
        first = _extract_decision_answer(response, "route", 0)
        parsed = _parse_choice_answer(
            first,
            allowed_choices=set(questions["route"]["criteria"].keys()),
            abstain_threshold=float(abstain_threshold),
        )
        if parsed["state"] in {"missing", "malformed"}:
            status = "malformed" if parsed["state"] == "malformed" else "partial"
            return {
                "enabled": True,
                "status": status,
                "answer_status": parsed["state"],
                "missing_answers": ["route"] if parsed["state"] == "missing" else [],
                "malformed_answers": ["route"] if parsed["state"] == "malformed" else [],
                "model": model,
                "advisory_only": True,
                "overrides_deterministic": False,
                "abstain_threshold": float(abstain_threshold),
                "confidence": None,
                "raw_choice": None,
                "recommendation": None,
                "probabilities": {},
            }
        choice = parsed["choice"]
        confidence = float(parsed["confidence"])
        abstained = parsed["state"] == "uncertain"
        return {
            "enabled": True,
            "status": "abstained" if abstained else "ok",
            "answer_status": "complete",
            "missing_answers": [],
            "malformed_answers": [],
            "model": model,
            "advisory_only": True,
            "overrides_deterministic": False,
            "abstain_threshold": float(abstain_threshold),
            "confidence": round(confidence, 4),
            "raw_choice": choice,
            "recommendation": None if abstained else choice,
            "probabilities": parsed["probabilities"],
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "enabled": True,
            "status": "unavailable",
            "reason": type(exc).__name__,
            "model": model,
            "advisory_only": True,
            "overrides_deterministic": False,
            "recommendation": None,
        }


def evaluate_visual_qa_advisory(
    *,
    qa_summary: Mapping[str, Any],
    image_data_url: str | None = None,
    enabled: bool = False,
    api_key: str | None = None,
    sdk_client: Any | None = None,
    accountant: Any | None = None,
    abstain_threshold: float = DEFAULT_DECISIONS_ABSTAIN_THRESHOLD,
    model: str = GEMINI_DECISIONS_MODEL,
) -> dict[str, Any]:
    """Optional advisory visual QA & review-queue triage using Gemini Decisions API."""
    if not enabled:
        return {
            "enabled": False,
            "status": "disabled",
            "model": model,
            "advisory_only": True,
            "overrides_deterministic": False,
            "triage": None,
        }
    if sdk_client is None:
        resolved_key, _ = resolve_gemini_key_with_source(api_key, allow_ocr_fallback=True)
        if not resolved_key:
            return {
                "enabled": True,
                "status": "unavailable",
                "reason": "missing_gemini_credentials",
                "model": model,
                "advisory_only": True,
                "overrides_deterministic": False,
                "triage": None,
            }
        client = _create_decisions_client(resolved_key)
    else:
        client = sdk_client

    questions = {
        "noul_risk": {
            "type": "noul",
            "instructions": (
                "Evaluate whether the translated legal document metrics indicate complete, faithful legal parity "
                "without unresolved omissions or structural corruption."
            ),
            "criteria": {
                "true_description": "Consistent translation telemetry without unresolved numeric, citation, or validator anomalies.",
                "false_description": "Telemetry or image indicators show potential omissions, mismatches, or review-worthy defects.",
            },
        },
        "triage": {
            "type": "choice",
            "instructions": "Select the additive operator QA triage recommendation.",
            "criteria": {
                "pass": "Low risk; routine operator review.",
                "spot_check": "Moderate risk; recommend spot-checking flagged sections.",
                "priority_review": "Elevated risk; prioritize operator inspection before delivery.",
            },
        },
    }
    input_items = _build_decision_input(
        f"Visual & deterministic QA telemetry:\n{json.dumps(dict(qa_summary), sort_keys=True)}",
        image_data_url=image_data_url,
    )
    try:
        response = _accounted_decision_create(
            client=client,
            accountant=accountant,
            input_items=input_items,
            questions=questions,
            model=model,
        )
        noul_ans = _extract_decision_answer(response, "noul_risk", 0)
        choice_ans = _extract_decision_answer(response, "triage", 1)
        parsed_noul = _parse_noul_answer(noul_ans, abstain_threshold=float(abstain_threshold))
        parsed_choice = _parse_choice_answer(
            choice_ans,
            allowed_choices=set(questions["triage"]["criteria"].keys()),
            abstain_threshold=float(abstain_threshold),
        )
        missing_answers: list[str] = []
        malformed_answers: list[str] = []
        if parsed_noul["state"] == "missing":
            missing_answers.append("noul_risk")
        elif parsed_noul["state"] == "malformed":
            malformed_answers.append("noul_risk")
        if parsed_choice["state"] == "missing":
            missing_answers.append("triage")
        elif parsed_choice["state"] == "malformed":
            malformed_answers.append("triage")

        noul_val = parsed_noul["noul"]
        noul_conf = parsed_noul["confidence"]
        choice = parsed_choice["choice"]
        choice_conf = parsed_choice["confidence"]
        probabilities = parsed_choice["probabilities"]

        if malformed_answers:
            status = "malformed"
            answer_status = "malformed"
            triage_val = None
        elif missing_answers:
            status = "partial"
            answer_status = "partial"
            triage_val = None
        elif parsed_choice["state"] == "uncertain":
            status = "abstained"
            answer_status = "complete"
            triage_val = None
        else:
            status = "ok"
            answer_status = "complete"
            triage_val = choice

        reported_conf = choice_conf if choice_conf is not None else noul_conf
        return {
            "enabled": True,
            "status": status,
            "answer_status": answer_status,
            "missing_answers": missing_answers,
            "malformed_answers": malformed_answers,
            "model": model,
            "advisory_only": True,
            "overrides_deterministic": False,
            "abstain_threshold": float(abstain_threshold),
            "confidence": round(reported_conf, 4) if reported_conf is not None else None,
            "choice_confidence": round(choice_conf, 4) if choice_conf is not None else None,
            "noul": round(noul_val, 4) if noul_val is not None else None,
            "noul_confidence": round(noul_conf, 4) if noul_conf is not None else None,
            "raw_choice": choice,
            "triage": triage_val,
            "probabilities": probabilities,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "enabled": True,
            "status": "unavailable",
            "reason": type(exc).__name__,
            "model": model,
            "advisory_only": True,
            "overrides_deterministic": False,
            "triage": None,
        }


def evaluate_structural_parity_advisory(
    *,
    structural_summary: Mapping[str, Any],
    sample_page_image_data_url: str | None = None,
    enabled: bool = False,
    api_key: str | None = None,
    sdk_client: Any | None = None,
    accountant: Any | None = None,
    abstain_threshold: float = DEFAULT_DECISIONS_ABSTAIN_THRESHOLD,
    model: str = GEMINI_DECISIONS_MODEL,
) -> dict[str, Any]:
    """Optional advisory structural parity check comparing DOCX IR telemetry vs visual page."""
    if not enabled:
        return {
            "enabled": False,
            "status": "disabled",
            "model": model,
            "advisory_only": True,
            "overrides_deterministic": False,
            "parity_triage": None,
        }
    if sdk_client is None:
        resolved_key, _ = resolve_gemini_key_with_source(api_key, allow_ocr_fallback=True)
        if not resolved_key:
            return {
                "enabled": True,
                "status": "unavailable",
                "reason": "missing_gemini_credentials",
                "model": model,
                "advisory_only": True,
                "overrides_deterministic": False,
                "parity_triage": None,
            }
        client = _create_decisions_client(resolved_key)
    else:
        client = sdk_client

    questions = {
        "parity_severity": {
            "type": "noul",
            "instructions": (
                "Evaluate whether the reconstructed DOCX structural regions (tables, columns, stationery headers/footers, "
                "and archetypes) align coherently with the document structure."
            ),
            "criteria": {
                "true_description": "Structural layout metrics capture document tables, columns, and stationery coherently.",
                "false_description": "Document shows flat collapse or missing structural hierarchy that warrants review.",
            },
        },
        "triage": {
            "type": "choice",
            "instructions": "Classify structural layout parity risk for operator review.",
            "criteria": {
                "aligned": "Structure matches expected legal layout closely.",
                "minor_differences": "Structure is mostly aligned with minor formatting differences.",
                "needs_review": "Significant structural mismatch suspected; review generated Word layout.",
            },
        },
    }
    input_items = _build_decision_input(
        f"Structural DOCX reconstruction summary:\n{json.dumps(dict(structural_summary), sort_keys=True)}",
        image_data_url=sample_page_image_data_url,
    )
    try:
        response = _accounted_decision_create(
            client=client,
            accountant=accountant,
            input_items=input_items,
            questions=questions,
            model=model,
        )
        noul_ans = _extract_decision_answer(response, "parity_severity", 0)
        choice_ans = _extract_decision_answer(response, "triage", 1)
        parsed_noul = _parse_noul_answer(noul_ans, abstain_threshold=float(abstain_threshold))
        parsed_choice = _parse_choice_answer(
            choice_ans,
            allowed_choices=set(questions["triage"]["criteria"].keys()),
            abstain_threshold=float(abstain_threshold),
        )
        missing_answers: list[str] = []
        malformed_answers: list[str] = []
        if parsed_noul["state"] == "missing":
            missing_answers.append("parity_severity")
        elif parsed_noul["state"] == "malformed":
            malformed_answers.append("parity_severity")
        if parsed_choice["state"] == "missing":
            missing_answers.append("triage")
        elif parsed_choice["state"] == "malformed":
            malformed_answers.append("triage")

        noul_val = parsed_noul["noul"]
        noul_conf = parsed_noul["confidence"]
        choice = parsed_choice["choice"]
        choice_conf = parsed_choice["confidence"]

        if malformed_answers:
            status = "malformed"
            answer_status = "malformed"
            parity_triage_val = None
        elif missing_answers:
            status = "partial"
            answer_status = "partial"
            parity_triage_val = None
        elif parsed_choice["state"] == "uncertain":
            status = "abstained"
            answer_status = "complete"
            parity_triage_val = None
        else:
            status = "ok"
            answer_status = "complete"
            parity_triage_val = choice

        reported_conf = choice_conf if choice_conf is not None else noul_conf
        return {
            "enabled": True,
            "status": status,
            "answer_status": answer_status,
            "missing_answers": missing_answers,
            "malformed_answers": malformed_answers,
            "model": model,
            "advisory_only": True,
            "overrides_deterministic": False,
            "abstain_threshold": float(abstain_threshold),
            "confidence": round(reported_conf, 4) if reported_conf is not None else None,
            "choice_confidence": round(choice_conf, 4) if choice_conf is not None else None,
            "noul": round(noul_val, 4) if noul_val is not None else None,
            "noul_confidence": round(noul_conf, 4) if noul_conf is not None else None,
            "raw_choice": choice,
            "parity_triage": parity_triage_val,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "enabled": True,
            "status": "unavailable",
            "reason": type(exc).__name__,
            "model": model,
            "advisory_only": True,
            "overrides_deterministic": False,
            "parity_triage": None,
        }
