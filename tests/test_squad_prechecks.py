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


def test_a_result_that_recites_the_context_is_flagged_but_an_applied_one_is_not():
    context = (
        "• Halden-Verfahren 88 (Verfahren): ANZUGSMOMENT 148 Nm | BENOETIGT_QUALIFIKATION Zertifikat Sigma-3 | "
        "STILLSTAND 5 Stunden | Quartz-Tausch 31 (Verfahren): ANZUGSMOMENT 62 Nm | STILLSTAND 3 Stunden"
    )
    recited = (
        "Halden-Verfahren 88 (Verfahren): ANZUGSMOMENT 148 Nm | BENOETIGT_QUALIFIKATION Zertifikat Sigma-3 | "
        "STILLSTAND 5 Stunden | Quartz-Tausch 31 (Verfahren): ANZUGSMOMENT 62 Nm | STILLSTAND 3 Stunden und so weiter"
    )
    applied = (
        "Der Kessel-Rotor ist nach 80 Betriebsstunden fällig, weil sein Intervall 1730 beträgt und er bei 1650 steht. "
        "Er wird mit 148 Nm angezogen, der Techniker braucht Sigma-3, und die Anlage steht dafür 5 Stunden still."
    )
    spec = _spec()
    assert any("restates" in f for f in precheck_result(spec, _res(body=recited), set(), "", context))
    assert not any("restates" in f for f in precheck_result(spec, _res(body=applied), set(), "", context))
    assert not any("restates" in f for f in precheck_result(spec, _res(body=recited), set(), "", ""))


def test_german_question_english_answer_is_flagged():
    from services.squad.prechecks import is_blocking

    body = (
        "Slow start doubles the congestion window every round trip until the threshold is reached, "
        "then congestion avoidance grows it linearly over time."
    )
    out = precheck_result(
        _spec(), _res(body=body, evidence=[]), set(),
        question="Erkläre bitte den Unterschied zwischen TCP und QUIC und was das für die Latenz bedeutet.",
    )
    assert any("answer language differs" in f for f in out)
    assert all(is_blocking(f) for f in out if "answer language differs" in f)


def test_matching_language_is_not_flagged():
    body = "Slow start doubles the congestion window every round trip until the threshold is reached."
    assert not any(
        "answer language differs" in f
        for f in precheck_result(_spec(), _res(body=body, evidence=[]), set(), question="How do TCP and QUIC differ?")
    )
    german = "Der Sender verdoppelt das Fenster pro Round Trip, bis der Schwellwert erreicht ist, danach wächst es linear."
    assert not any(
        "answer language differs" in f
        for f in precheck_result(
            _spec(), _res(body=german, evidence=[]), set(),
            question="Erkläre bitte, wie TCP das Fenster steuert und was das bedeutet.",
        )
    )


def test_short_body_language_check_is_silent():
    assert not any(
        "answer language differs" in f
        for f in precheck_result(_spec(), _res(body="ok short", evidence=[]), set(), question="Erkläre bitte TCP und QUIC im Detail.")
    )


def test_word_target_miss_is_flagged():
    spec = SquadTaskSpec(id="a", task="t", acceptance=["about 200 words per section"])
    out = precheck_result(spec, _res(body="Too short.", evidence=[]), set())
    assert any("below half the requested word target" in f for f in out)


def test_word_target_met_is_not_flagged():
    spec = SquadTaskSpec(id="a", task="t", acceptance=["about 20 words"])
    body = " ".join(["word"] * 25) + " [K1]"
    assert not any("below half" in f for f in precheck_result(spec, _res(body=body), {"K1"}))


def test_no_word_target_means_no_check():
    assert not any("below half" in f for f in precheck_result(_spec(), _res(body="Short.", evidence=[]), set()))
