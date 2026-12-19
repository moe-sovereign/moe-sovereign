"""Tests for services.quality_gate trace assertion tier handling (WP0 bugfix)."""
from services.quality_gate import evaluate_quality_gate


def test_quality_gate_trace_assertion_tiers_pass():
    """Valid trace passes check_trace_assertion_tiers without NameError."""
    state = {
        "trust_verdict": "PROCEED",
        "verifier_verdict": "PROCEED",
        "plan": {"tasks": []},
        "final_response": "All calculations completed successfully with verified result 42.",
        "trace": {
            "egress_local_only": True,
            "canonical_json_hash": "a" * 64,
            "trust_verdict": "PROCEED",
        },
    }
    decision = evaluate_quality_gate(state)
    assert decision.action == "pass"
    assert decision.reason == ""


def test_quality_gate_trace_assertion_tiers_block():
    """Failing trace tier blocks deterministically via check_trace_assertion_tiers."""
    state = {
        "trust_verdict": "PROCEED",
        "plan": {"tasks": []},
        "final_response": "Output payload",
        "dspy_trace": {
            "egress_local_only": False,
            "canonical_json_hash": "b" * 64,
            "trust_verdict": "PROCEED",
        },
    }
    decision = evaluate_quality_gate(state)
    assert decision.action == "block"
    assert decision.reason.startswith("dspy_tier1_failed:")
