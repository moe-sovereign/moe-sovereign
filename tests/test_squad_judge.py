import json
from types import SimpleNamespace

import pytest

from services.squad.contracts import apply_squad_plan_contract
from services.squad.judge import squad_merge

BODY_A = "Slow start doubles the congestion window every round trip until a threshold is reached."
BODY_B = "QUIC combines transport and TLS 1.3 handshakes and therefore needs fewer round trips."


def _worker_raw(body: str, evidence: str = "") -> str:
    ev = f"EVIDENCE:\n- {evidence}" if evidence else "EVIDENCE:"
    return f"[qwen3.5:9b / general]: STATUS: done\nRESULT:\n{body}\n{ev}"


def _state(raw_a=None, raw_b=None, kb_ids=()):
    plan, _ = apply_squad_plan_contract(
        [
            {"id": "a", "task": "TCP slow start", "category": "general", "acceptance": ["names slow start"]},
            {"id": "b", "task": "QUIC handshake", "category": "general", "acceptance": ["mentions round trips"]},
        ],
        "How do TCP and QUIC differ?", 4,
    )
    return {
        "input": "How do TCP and QUIC differ?",
        "plan": plan,
        "squad_pool": ["w1", "w2"],
        "squad_results": [
            {"task_id": "a", "raw": raw_a or _worker_raw(BODY_A), "kb_ids": list(kb_ids),
             "kb_context": "", "completion_tokens": 30, "seconds": 5.0, "endpoint": "w1"},
            {"task_id": "b", "raw": raw_b or _worker_raw(BODY_B), "kb_ids": list(kb_ids),
             "kb_context": "", "completion_tokens": 25, "seconds": 6.0, "endpoint": "w2"},
        ],
    }


class FakeJudge:
    def __init__(self, *outputs: str):
        self.outputs = list(outputs)
        self.calls: list[dict] = []

    async def __call__(self, state_, prompt, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        content = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        return SimpleNamespace(content=content, usage_metadata={"input_tokens": 900, "output_tokens": 55})


def _verdicts(a="ok", b="ok", **extra) -> str:
    return json.dumps({
        "verdicts": [{"id": "a", "verdict": a, "reason": "r"}, {"id": "b", "verdict": b, "reason": "r"}],
        "order": ["a", "b"], **extra,
    })


class FakeRework:
    def __init__(self, raw=None):
        self.raw = raw
        self.calls: list[tuple] = []
        self.preferred: list = []

    async def __call__(self, spec, kb_context, feedback, previous_body, state_, preferred_endpoint=None):
        self.calls.append((spec.id, feedback, previous_body))
        self.preferred.append(preferred_endpoint)
        return self.raw, {"prompt_tokens": 100, "completion_tokens": 40}


@pytest.mark.asyncio
async def test_all_ok_copies_worker_bodies_verbatim_without_rework():
    judge, rework = FakeJudge(_verdicts()), FakeRework()
    out = await squad_merge(_state(), judge, rework)
    assert out["final"] == f"{BODY_A}\n\n{BODY_B}"
    assert rework.calls == []
    m = out["metrics"]
    assert m["verdicts"] == {"ok": 2}
    assert m["retention_ratio"] > 0.95  # paragraph separators count toward the final text
    assert m["judge_completion_tokens"] == 55
    assert m["worker_completion_tokens"] == 55
    assert m["degraded"] is False
    assert len(judge.calls) == 1
    assert judge.calls[0]["think"] is False
    assert judge.calls[0]["max_output_tokens"] == 400 + 100 * 2
    assert "Do not solve the tasks" in judge.calls[0]["prompt"]


@pytest.mark.asyncio
async def test_redo_is_reworked_once_and_accepted():
    new_body = "Slow start doubles the window per round trip, then congestion avoidance grows it linearly."
    judge, rework = FakeJudge(_verdicts(a="redo")), FakeRework(_worker_raw(new_body))
    out = await squad_merge(_state(), judge, rework)
    assert [c[0] for c in rework.calls] == ["a"]
    assert out["final"] == f"{new_body}\n\n{BODY_B}"
    assert out["metrics"]["reworked"] == 1 and out["metrics"]["reworked_accepted"] == 1
    assert out["usage"]["completion_tokens"] == 55 + 40


@pytest.mark.asyncio
async def test_fix_passes_the_previous_answer_to_the_worker():
    judge, rework = FakeJudge(_verdicts(b="fix")), FakeRework(_worker_raw(BODY_B + " Corrected."))
    await squad_merge(_state(), judge, rework)
    assert rework.calls[0][0] == "b"
    assert rework.calls[0][2] == BODY_B


@pytest.mark.asyncio
async def test_failed_rework_leaves_a_note_instead_of_unverified_text():
    judge, rework = FakeJudge(_verdicts(a="redo")), FakeRework(None)
    out = await squad_merge(_state(), judge, rework)
    assert BODY_A not in out["final"]
    assert "This part could not be verified (a)" in out["final"]
    assert BODY_B in out["final"]
    assert out["metrics"]["unverified"] == 1


@pytest.mark.asyncio
async def test_invalid_judge_json_twice_falls_back_to_legacy_merger():
    judge = FakeJudge("all good, no json here")
    assert await squad_merge(_state(), judge, FakeRework()) is None
    assert len(judge.calls) == 2
    assert "invalid" in judge.calls[1]["prompt"]


@pytest.mark.asyncio
async def test_second_attempt_can_recover():
    judge = FakeJudge("not json", _verdicts())
    out = await squad_merge(_state(), judge, FakeRework())
    assert out is not None and len(judge.calls) == 2


@pytest.mark.asyncio
async def test_worker_error_forces_rework_even_if_judge_says_ok():
    judge, rework = FakeJudge(_verdicts()), FakeRework(_worker_raw(BODY_A))
    state_ = _state(raw_a="[qwen3.5:9b ERROR]: VRAM/HTTP")
    out = await squad_merge(state_, judge, rework)
    assert [c[0] for c in rework.calls] == ["a"]
    assert out["final"].startswith(BODY_A)
    assert rework.preferred == ["w1"]  # the rework goes back to the endpoint that already holds the model


@pytest.mark.asyncio
async def test_missing_citations_alone_do_not_force_a_rework():
    judge, rework = FakeJudge(_verdicts()), FakeRework()
    out = await squad_merge(_state(kb_ids=("K1", "K2")), judge, rework)
    assert rework.calls == []
    assert out["metrics"]["reworked"] == 0


@pytest.mark.asyncio
async def test_unknown_citation_forces_rework():
    judge, rework = FakeJudge(_verdicts()), FakeRework(_worker_raw(BODY_A, "[K1] quote"))
    state_ = _state(raw_a=_worker_raw(BODY_A, "[K9] invented"), kb_ids=("K1",))
    await squad_merge(state_, judge, rework)
    assert [c[0] for c in rework.calls] == ["a"]


@pytest.mark.asyncio
async def test_no_squad_results_means_legacy_merger():
    state_ = _state()
    state_["squad_results"] = []
    assert await squad_merge(state_, FakeJudge(_verdicts()), FakeRework()) is None


@pytest.mark.asyncio
async def test_judge_intro_bridges_and_order_are_used():
    verdicts = json.dumps({
        "verdicts": [{"id": "a", "verdict": "ok"}, {"id": "b", "verdict": "ok"}],
        "order": ["b", "a"], "intro": "Short answer below.", "bridges": {"a": "On TCP:"},
        "outro": "That is the difference.",
    })
    out = await squad_merge(_state(), FakeJudge(verdicts), FakeRework())
    assert out["final"] == f"Short answer below.\n\n{BODY_B}\n\nOn TCP:\n\n{BODY_A}\n\nThat is the difference."


@pytest.mark.asyncio
async def test_process_talk_in_intro_and_outro_is_not_shown_to_the_user():
    verdicts = json.dumps({
        "verdicts": [{"id": "a", "verdict": "ok"}, {"id": "b", "verdict": "ok"}],
        "order": ["a", "b"],
        "intro": "Evaluation of the four work orders regarding TCP.",
        "outro": "Task 2 requires factual correction.",
    })
    out = await squad_merge(_state(), FakeJudge(verdicts), FakeRework())
    assert out["final"] == f"{BODY_A}\n\n{BODY_B}"


@pytest.mark.asyncio
async def test_unverified_note_follows_the_language_of_the_question():
    state_ = _state()
    state_["input"] = "Erkläre bitte, wie sich TCP und QUIC unterscheiden und was das für die Latenz bedeutet."
    out = await squad_merge(state_, FakeJudge(_verdicts(a="redo")), FakeRework(None))
    assert "Dieser Teil konnte nicht verifiziert werden (a)" in out["final"]


@pytest.mark.asyncio
async def test_rework_outcomes_are_reported():
    judge, rework = FakeJudge(_verdicts(a="redo", b="fix")), FakeRework("STATUS: blocked\nno data")
    out = await squad_merge(_state(), judge, rework)
    outcomes = out["metrics"]["rework_outcomes"]
    assert set(outcomes) == {"a", "b"}
    assert all(v.startswith("rejected") for v in outcomes.values())


@pytest.mark.asyncio
async def test_foreign_script_forces_a_rework_even_if_the_judge_says_ok():
    judge, rework = FakeJudge(_verdicts()), FakeRework(_worker_raw(BODY_A))
    bad = _worker_raw("Slow start doubles the window, 拥塞控制 mechanism is then used for avoidance.")
    out = await squad_merge(_state(raw_a=bad), judge, rework)
    assert [c[0] for c in rework.calls] == ["a"]
    assert "拥塞" not in out["final"]


@pytest.mark.asyncio
async def test_reasons_of_non_ok_verdicts_are_reported_for_analysis():
    verdicts = json.dumps({
        "verdicts": [{"id": "a", "verdict": "ok"}, {"id": "b", "verdict": "fix", "reason": "too vague", "failed": [1]}],
        "order": ["a", "b"],
    })
    out = await squad_merge(_state(), FakeJudge(verdicts), FakeRework(_worker_raw(BODY_B)))
    assert out["metrics"]["verdict_reasons"] == {"b": {"verdict": "fix", "reason": "too vague", "failed": [1]}}


@pytest.mark.asyncio
async def test_judge_does_not_see_soft_findings():
    judge = FakeJudge(_verdicts())
    await squad_merge(_state(kb_ids=("K1", "K2")), judge, FakeRework())
    assert "no evidence is cited" not in judge.calls[0]["prompt"]
    assert "Automatic pre-check findings: none" in judge.calls[0]["prompt"]


@pytest.mark.asyncio
async def test_judge_sees_blocking_findings():
    judge = FakeJudge(_verdicts())
    await squad_merge(_state(raw_a="[qwen3.5:9b ERROR]: VRAM/HTTP"), judge, FakeRework(_worker_raw(BODY_A)))
    assert "worker blocked" in judge.calls[0]["prompt"]


@pytest.mark.asyncio
async def test_policy_redo_only_skips_fix_but_keeps_blocking(monkeypatch):
    monkeypatch.setenv("SQUAD_REWORK_POLICY", "redo_only")
    judge, rework = FakeJudge(_verdicts(b="fix")), FakeRework(_worker_raw(BODY_B))
    out = await squad_merge(_state(), judge, rework)
    assert rework.calls == []
    assert out["metrics"]["rework_skipped_by_policy"] == ["b"]
    assert BODY_B in out["final"]


@pytest.mark.asyncio
async def test_policy_redo_only_still_reworks_redo(monkeypatch):
    monkeypatch.setenv("SQUAD_REWORK_POLICY", "redo_only")
    judge, rework = FakeJudge(_verdicts(a="redo")), FakeRework(_worker_raw(BODY_A))
    out = await squad_merge(_state(), judge, rework)
    assert [c[0] for c in rework.calls] == ["a"]


@pytest.mark.asyncio
async def test_policy_off_marks_unverified_without_rework(monkeypatch):
    monkeypatch.setenv("SQUAD_REWORK_POLICY", "off")
    judge, rework = FakeJudge(_verdicts(a="redo")), FakeRework(_worker_raw(BODY_A))
    out = await squad_merge(_state(), judge, rework)
    assert rework.calls == []
    assert out["metrics"]["unverified"] == 1
    assert "could not be verified (a)" in out["final"]


@pytest.mark.asyncio
async def test_policy_default_all_is_bit_identical(monkeypatch):
    monkeypatch.delenv("SQUAD_REWORK_POLICY", raising=False)
    judge, rework = FakeJudge(_verdicts(a="fix")), FakeRework(_worker_raw(BODY_A))
    out = await squad_merge(_state(), judge, rework)
    assert [c[0] for c in rework.calls] == ["a"]
    assert out["metrics"]["rework_policy"] == "all"
