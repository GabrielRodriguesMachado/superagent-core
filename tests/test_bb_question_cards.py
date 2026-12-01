import pytest
from helpers import question_interaction

from superagent.adapters import _bb as bb

QUESTIONS = (("toolu_1:q1", True), ("toolu_1:q2", True))
THREADS = [{"id": "thr_test_1", "title": "Ensaio"}]
ANSWERS = {
    "toolu_1:q1": {"selected": [], "freeText": "texto"},
    "toolu_1:q2": {"selected": [], "freeText": "texto"},
}


def receipt(card, status="resolving", **changes):
    return {
        "id": card["id"],
        "threadId": card["threadId"],
        "status": status,
        "resolution": {"kind": "user_answer", "answers": ANSWERS},
        **changes,
    }


@pytest.mark.parametrize("status", ["resolving", "resolved"])
def test_answer_receipt_accepts_resolving_and_resolved_without_decision(fake_bb, status):
    card = question_interaction(questions=QUESTIONS)
    fake_bb.configure(interactions=[card], answer={"response": receipt(card, status)})
    assert bb.answer_questions(card, "thr_test_1", "texto")["status"] == status


@pytest.mark.parametrize(
    "change",
    [
        {"resolution": {"kind": "user_answer", "answers": {"toolu_1:q1": ANSWERS["toolu_1:q1"]}}},
        {"threadId": "thr_outro"},
        {"resolution": {"kind": "approval", "answers": ANSWERS}},
    ],
)
def test_answer_receipt_rejects_missing_answer_other_thread_or_other_kind(fake_bb, change):
    card = question_interaction(questions=QUESTIONS)
    fake_bb.configure(interactions=[card], answer={"response": receipt(card, **change)})
    with pytest.raises(bb.BBError, match="Recibo da resposta à pergunta do BB inválido"):
        bb.answer_questions(card, "thr_test_1", "texto")


@pytest.mark.parametrize(
    "questions",
    [
        [],
        [{"id": "", "allowFreeText": True}],
        [{"id": "toolu_1:q1"}],
        [{"id": "toolu_1:q1", "allowFreeText": "sim"}],
    ],
)
def test_pending_question_with_invalid_format_raises(fake_bb, questions):
    card = question_interaction()
    card["payload"]["questions"] = questions
    fake_bb.configure(threads=THREADS, interactions=[card])
    with pytest.raises(bb.BBError, match="Pergunta do BB inválida"):
        bb.pending_interactions("thr_test_1")


def test_question_refusing_free_text_is_listed_and_valid(fake_bb):
    fake_bb.configure(threads=THREADS, interactions=[question_interaction(questions=(("toolu_1:q1", False),))])
    (card,) = bb.pending_interactions("thr_test_1")
    assert bb.accepts_free_text(card) is False


@pytest.mark.parametrize(("flags", "expected"), [((True, True), True), ((True, False), False)])
def test_accepts_free_text_requires_every_question(flags, expected):
    questions = tuple((f"toolu_1:q{position}", flag) for position, flag in enumerate(flags, 1))
    assert bb.accepts_free_text(question_interaction(questions=questions)) is expected
