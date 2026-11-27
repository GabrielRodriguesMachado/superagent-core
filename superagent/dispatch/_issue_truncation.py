from ..delivery import publication

ISSUE_TRUNCATION_KEY = "read:issue-truncated"


def enqueue_issue_truncation(db, task_id, number, removed, request_effect_id):
    if (
        not removed
        or db.execute(
            "SELECT 1 FROM effects WHERE task_id = ? AND dedupe_key = ?", (task_id, ISSUE_TRUNCATION_KEY)
        ).fetchone()
    ):
        return
    body = (
        "O texto desta issue passa do limite de 10.000 caracteres por mensagem. "
        f"O worker e o revisor recebem o texto sem os últimos {removed} caracteres. "
        "Para o pedido chegar inteiro, reduza o texto da issue."
    )
    publication.enqueue(
        db, task_id, "comment", ISSUE_TRUNCATION_KEY, {"number": number, "body": body}, depends_on=request_effect_id
    )
