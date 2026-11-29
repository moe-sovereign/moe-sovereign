from services.squad.assemble import assemble_response, retention_ratio
from services.squad.contracts import SquadJudgeOutput, SquadVerdict


def _judge(order, **extra) -> SquadJudgeOutput:
    return SquadJudgeOutput(
        verdicts=[SquadVerdict(id=i, verdict="ok") for i in order], order=order, **extra
    )


def test_order_is_followed_and_bodies_are_verbatim():
    judge = _judge(["b", "a"])
    bodies = {"a": "Text A with  odd   spacing.", "b": "Text B."}
    out = assemble_response(judge, bodies, {})
    assert out == "Text B.\n\nText A with  odd   spacing."


def test_missing_body_uses_note():
    judge = _judge(["a", "b"])
    out = assemble_response(judge, {"a": "ok part"}, {"b": "This part could not be verified: b"})
    assert out.endswith("This part could not be verified: b")


def test_intro_bridges_and_outro():
    judge = _judge(["a", "b"], intro="Intro.", bridges={"b": "Next."}, outro="Done.")
    out = assemble_response(judge, {"a": "A", "b": "B"}, {})
    assert out == "Intro.\n\nA\n\nNext.\n\nB\n\nDone."


def test_retention_is_one_without_intro_and_outro():
    judge = _judge(["a", "b"])
    bodies = {"a": "Alpha part.", "b": "Beta part."}
    final = assemble_response(judge, bodies, {})
    ratio = retention_ratio(final, list(bodies.values()))
    assert ratio > 0.9
    assert ratio <= 1.0


def test_retention_drops_when_judge_rewrites():
    assert retention_ratio("a completely different text", ["Alpha part."]) == 0.0
    assert retention_ratio("", ["x"]) == 0.0


def test_user_facing_drops_process_talk_and_keeps_content():
    from services.squad.assemble import user_facing

    assert user_facing("Evaluation of the four work orders.") == ""
    assert user_facing("Task 2 requires factual correction.") == ""
    assert user_facing("Der Worker hat das Urteil geprüft.") == ""
    assert user_facing("TCP and QUIC differ mainly in the handshake.") == "TCP and QUIC differ mainly in the handshake."
    assert user_facing("") == ""


def test_language_detection_and_note_text():
    from services.squad.assemble import looks_german, unverified_note

    assert looks_german("Erkläre bitte, wie TCP und QUIC sich unterscheiden.")
    assert not looks_german("Explain how TCP and QUIC differ in the handshake.")
    assert unverified_note("t1", "unclear", german=True).startswith("Dieser Teil konnte nicht verifiziert werden (t1)")
    assert unverified_note("t1", "", german=False) == "This part could not be verified (t1):"
