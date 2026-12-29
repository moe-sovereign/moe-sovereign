"""Strict, versioned expert-template contracts for deliberation.

The planner LLM does not own these controls. Templates and deterministic
runtime signals decide whether deliberation is permitted and how much bounded
capacity it may consume.
"""

from __future__ import annotations

from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


ActivationMode = Literal["disabled", "adaptive", "required"]
DeliberationMode = Literal["micro", "moderated", "auto"]
FallbackMode = Literal["standard", "fail"]
GuidanceProfile = Literal["guided", "lean"]


class DeliberationPolicyError(ValueError):
    """Raised when an explicit template policy violates its contract."""


class DeliberationPolicy(BaseModel):
    """Policy snapshot controlling a single request's deliberation workflow."""

    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["1.0"] = "1.0"
    activation: ActivationMode = "disabled"
    mode: DeliberationMode = "auto"
    # Expert-turn guidance (Freehand experiment, plan box 03). Operator-only:
    # resolved from validated configuration in the moe-auto compiler path, never
    # selectable by user prompt or model output. ``guided`` preserves the
    # historical rendering byte-for-byte; ``lean`` is implemented in box 04.
    guidance_profile: GuidanceProfile = "guided"
    # Freehand box 05: opt-in one-line host resource status on participant
    # turns, and a separate default-off extractive context-selection policy.
    # Both are operator-only, like guidance_profile.
    resource_meter: bool = False
    context_selection: bool = False

    min_agents: int = Field(default=2, ge=2, le=12)
    initial_agent_cap: int = Field(default=6, ge=2, le=12)
    reserve_agents: int = Field(default=2, ge=0, le=6)
    absolute_max_agents: int = Field(default=8, ge=2, le=12)

    min_rounds: int = Field(default=1, ge=1, le=8)
    initial_round_cap: int = Field(default=3, ge=1, le=8)
    reserve_rounds: int = Field(default=2, ge=0, le=4)
    absolute_max_rounds: int = Field(default=5, ge=1, le=8)

    max_model_calls: int = Field(default=18, ge=1, le=96)
    max_turn_tokens: int = Field(default=768, ge=128, le=4096)
    moderator_interval: int = Field(default=1, ge=1, le=8)
    estimated_turn_seconds: float = Field(default=20.0, ge=0.1, le=900.0)
    synthesis_reserve_seconds: float = Field(default=30.0, ge=0.0, le=1800.0)
    convergence_threshold: float = Field(default=0.82, ge=0.0, le=1.0)
    repetition_threshold: float = Field(default=0.78, ge=0.0, le=1.0)

    fallback: FallbackMode = "standard"

    @model_validator(mode="after")
    def _validate_bounds(self) -> "DeliberationPolicy":
        if self.initial_agent_cap < self.min_agents:
            raise ValueError("initial_agent_cap must be >= min_agents")
        if self.absolute_max_agents < self.initial_agent_cap:
            raise ValueError("absolute_max_agents must be >= initial_agent_cap")
        if self.initial_round_cap < self.min_rounds:
            raise ValueError("initial_round_cap must be >= min_rounds")
        if self.absolute_max_rounds < self.initial_round_cap:
            raise ValueError("absolute_max_rounds must be >= initial_round_cap")
        if self.mode == "micro" and self.max_model_calls < 3:
            raise ValueError("micro deliberation requires at least three model calls")
        return self


def parse_deliberation_policy(raw: Mapping[str, Any] | None) -> DeliberationPolicy:
    """Validate an explicit policy without coercing invalid template values."""

    if raw is None:
        return DeliberationPolicy()
    if not isinstance(raw, Mapping):
        raise DeliberationPolicyError("deliberation_policy must be an object")
    try:
        return DeliberationPolicy.model_validate(dict(raw))
    except ValidationError as exc:
        # Do not include the full template payload in the exception. Pydantic's
        # compact error list contains field locations and validation messages.
        details = "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in exc.errors(include_input=False)
        )
        raise DeliberationPolicyError(
            f"invalid deliberation_policy: {details}"
        ) from exc


def legacy_deliberation_policy(enabled: bool) -> DeliberationPolicy:
    """Preserve the existing global J-MoE micro-debate behavior.

    Templates created before schema 1.0 have no explicit policy. While the
    compatibility flag is enabled they retain the established three-call
    answer/critique/rebuttal flow. New and updated templates can opt out with
    ``activation=disabled``.
    """

    if not enabled:
        return DeliberationPolicy()
    return DeliberationPolicy(
        activation="required",
        mode="micro",
        min_agents=2,
        initial_agent_cap=2,
        reserve_agents=0,
        absolute_max_agents=2,
        min_rounds=1,
        initial_round_cap=1,
        reserve_rounds=0,
        absolute_max_rounds=1,
        max_model_calls=3,
        moderator_interval=1,
    )


def analytical_reasoning_policy() -> DeliberationPolicy:
    """Policy preset for structured analytical tasks with verifiable answers.

    Designed for tasks where correctness can be checked (ARC-AGI, math proofs,
    logic puzzles, algorithm correctness). Uses a focused four-agent panel with
    a higher convergence bar and two specialised roles not in the generic roster:
    counterexample_hunter and simplicity_checker (defined in runtime.py).

    Activation is adaptive — only fires when complexity=complex or cynefin=COMPLEX/
    COMPLICATED with multiple domains. Falls back to micro-debate on tight budgets.
    """
    return parse_deliberation_policy(
        {
            "schema_version": "1.0",
            "activation": "adaptive",
            "mode": "moderated",
            "min_agents": 2,
            "initial_agent_cap": 4,
            "reserve_agents": 2,
            "absolute_max_agents": 6,
            "min_rounds": 1,
            "initial_round_cap": 2,
            "reserve_rounds": 1,
            "absolute_max_rounds": 3,
            "convergence_threshold": 0.88,
            "max_model_calls": 12,
            "max_turn_tokens": 512,
            "fallback": "standard",
        }
    )


def dynamic_deliberation_policy(
    activation: str = "adaptive",
    guidance_profile: str = "guided",
    resource_meter: bool = False,
    context_selection: bool = False,
) -> DeliberationPolicy:
    """Build the validated policy emitted by the ``moe-auto`` compiler.

    Unknown ``guidance_profile`` values fail validation (DeliberationPolicyError),
    never silently fall back.
    """

    return parse_deliberation_policy(
        {
            "schema_version": "1.0",
            "activation": activation,
            "mode": "auto",
            "guidance_profile": guidance_profile,
            "resource_meter": bool(resource_meter),
            "context_selection": bool(context_selection),
        }
    )
