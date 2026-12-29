from __future__ import annotations

import pytest

from admin_ui.deliberation_policy import (
    legacy_deliberation_policy as admin_legacy_policy,
    validate_deliberation_policy as validate_admin_policy,
)
from services.deliberation.contracts import (
    legacy_deliberation_policy,
    parse_deliberation_policy,
)


def test_admin_and_runtime_policy_defaults_stay_identical():
    assert validate_admin_policy(None) == parse_deliberation_policy(None).model_dump(mode="json")
    assert admin_legacy_policy() == legacy_deliberation_policy(True).model_dump(mode="json")


def test_admin_and_runtime_normalize_same_explicit_policy():
    raw = {
        "activation": "adaptive",
        "mode": "moderated",
        "initial_agent_cap": 4,
        "reserve_agents": 1,
        "absolute_max_agents": 5,
        "initial_round_cap": 2,
        "reserve_rounds": 1,
        "absolute_max_rounds": 3,
        "max_model_calls": 20,
        "max_turn_tokens": 640,
    }
    assert validate_admin_policy(raw) == parse_deliberation_policy(raw).model_dump(mode="json")


@pytest.mark.parametrize(
    "raw",
    [
        {"activation": "sometimes"},
        {"activation": "adaptive", "unknown": True},
        {"min_agents": 5, "initial_agent_cap": 4},
        {"max_turn_tokens": 64},
        {"guidance_profile": "aggressive"},
        {"guidance_profile": True},
    ],
)
def test_admin_and_runtime_both_reject_invalid_policy(raw):
    with pytest.raises(ValueError):
        validate_admin_policy(raw)
    with pytest.raises(ValueError):
        parse_deliberation_policy(raw)


def test_guidance_profile_omitted_defaults_to_guided_on_both_sides():
    assert parse_deliberation_policy(None).guidance_profile == "guided"
    assert validate_admin_policy(None)["guidance_profile"] == "guided"
    assert validate_admin_policy(None) == parse_deliberation_policy(None).model_dump(mode="json")


def test_guidance_profile_lean_parses_identically_in_admin_and_runtime():
    raw = {"activation": "adaptive", "mode": "auto", "guidance_profile": "lean"}
    assert validate_admin_policy(raw) == parse_deliberation_policy(raw).model_dump(mode="json")
    assert validate_admin_policy(raw)["guidance_profile"] == "lean"


def test_stored_version_1_policies_without_guidance_still_parse():
    # Templates saved before guidance_profile existed must keep executing.
    raw = {
        "schema_version": "1.0",
        "activation": "required",
        "mode": "micro",
        "min_agents": 2,
        "initial_agent_cap": 2,
        "reserve_agents": 0,
        "absolute_max_agents": 2,
        "min_rounds": 1,
        "initial_round_cap": 1,
        "reserve_rounds": 0,
        "absolute_max_rounds": 1,
        "max_model_calls": 3,
        "moderator_interval": 1,
    }
    policy = parse_deliberation_policy(raw)
    assert policy.guidance_profile == "guided"
    assert policy.model_dump(mode="json")["guidance_profile"] == "guided"


def test_dynamic_compiler_policy_carries_and_validates_guidance_profile():
    from services.deliberation.contracts import (
        DeliberationPolicyError,
        dynamic_deliberation_policy,
    )

    assert dynamic_deliberation_policy("adaptive").guidance_profile == "guided"
    assert dynamic_deliberation_policy("required", "lean").model_dump(mode="json")[
        "guidance_profile"
    ] == "lean"
    with pytest.raises(DeliberationPolicyError):
        dynamic_deliberation_policy("adaptive", "wild")


def test_meter_and_context_selection_flags_mirror_across_admin_and_runtime():
    # Box 05 defaults are off on both sides; explicit values parse identically.
    assert validate_admin_policy(None)["resource_meter"] is False
    assert validate_admin_policy(None)["context_selection"] is False
    raw = {"activation": "adaptive", "mode": "auto",
           "resource_meter": True, "context_selection": True}
    assert validate_admin_policy(raw) == parse_deliberation_policy(raw).model_dump(mode="json")
    policy = parse_deliberation_policy(raw)
    assert policy.resource_meter is True and policy.context_selection is True
    # strict booleans: strings are rejected on both sides
    with pytest.raises(ValueError):
        validate_admin_policy({"resource_meter": "yes"})
    with pytest.raises(ValueError):
        parse_deliberation_policy({"context_selection": 1})
