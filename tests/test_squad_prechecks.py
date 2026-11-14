from services.squad.contracts import SquadTaskSpec, SquadWorkerResult
from services.squad.prechecks import precheck_result


def _spec() -> SquadTaskSpec:
    return SquadTaskSpec(id="a", task="t", acceptance=["c"])


def _res(**kw) -> SquadWorkerResult:
    base = dict(task_id="a", body="A reasonably long worker answer. [K1]", evidence=["[K1] quote"])
    base.update(kw)
    return SquadWorkerResult(**base)


def test_clean_result_passes():
    assert precheck_result(_spec(), _res(), {"K1", "K2"}) == []


def test_missing_result():
    assert precheck_result(_spec(), None, set()) == ["no worker result"]


def test_blocked_result():
    out = precheck_result(_spec(), _res(status="blocked", body="", blocked_reason="no data"), set())
    assert out == ["worker blocked: no data"]


def test_short_body():
    out = precheck_result(_spec(), _res(body="ok", evidence=[]), set())
    assert any("shorter than 20" in f for f in out)


def test_unknown_evidence_id():
    out = precheck_result(_spec(), _res(evidence=["[K9] invented"]), {"K1"})
    assert any("K9" in f for f in out)


def test_context_provided_but_no_evidence_cited():
    out = precheck_result(
        _spec(), _res(body="A long enough answer without any citation at all.", evidence=[]), {"K1"}
    )
    assert any("no evidence is cited" in f for f in out)


def test_no_context_and_no_evidence_is_fine():
    res = _res(body="A long enough answer without any citation at all.", evidence=[])
    assert precheck_result(_spec(), res, set()) == []


def test_soft_findings_do_not_force_rework():
    from services.squad.prechecks import is_blocking

    assert is_blocking("result is empty or shorter than 20 characters")
    assert is_blocking("cites unknown evidence id(s): K9")
    assert is_blocking("worker blocked: x")
    assert not is_blocking("knowledge context was provided but no evidence is cited")


def test_foreign_script_in_a_non_cjk_answer_is_a_blocking_finding():
    from services.squad.prechecks import is_blocking

    body = "TCP nutzt einen Handshake und 拥塞控制 mechanism wird erwähnt."
    out = precheck_result(_spec(), _res(body=body, evidence=[]), set(), question="Vergleiche TCP und QUIC.")
    assert any("CJK" in f for f in out)
    assert all(is_blocking(f) for f in out if "CJK" in f)


def test_cjk_is_fine_when_the_question_itself_is_cjk():
    body = "TCP 使用三次握手，而 QUIC 减少了往返次数。"
    assert precheck_result(_spec(), _res(body=body, evidence=[]), set(), question="比较 TCP 和 QUIC。") == []
