import json
import re
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from sqlite3 import Connection
from typing import cast

from ..adapters import Event, PublicationAPI, bb
from ..common import (
    FOLLOW_UP_REVIEW_PREFIX,
    BBConfig,
    Config,
    JSONObject,
    ReadingRow,
    ReadRequest,
    ReadSection,
    ReadType,
    ReviewConfig,
    SuperagentError,
    bounded_text,
    redact,
)
from ..delivery import effects, publication, thread_observations
from ..improvement import InvestigationReading, PortraitReading, investigation
from ..memory import NotesReading
from ._review import ReviewReading, follow_up_count, refuse_pr_review
from ._review_evidence import review_captures

_READ_TYPES: dict[str, type[ReadType]] = {
    'review': ReviewReading,
    'notes': NotesReading,
    'portrait': PortraitReading,
    'investigation': InvestigationReading,
}
READING_QUESTION_TEXT = (
    'Não há pessoa acompanhando esta thread. Siga com o que você tem e escreva a dúvida na resposta final deste turno.'
)


def review_command(body: str, login: str, *, owned: bool = False) -> re.Match[str] | None:
    mention = rf'@(?i:{re.escape(login)})\s+'
    prefix = f'(?:{mention})?' if owned else mention
    return re.fullmatch(prefix + r'/revisar(?:\s+(?P<focus>.*))?', body.strip(), re.DOTALL)


def request_review(db: Connection, config: Config, event: Event, task: ReadingRow | None, focus: str | None) -> None:
    task_id = task['id'] if task is not None else None
    commit = task['last_delivered_commit'] if task is not None else None
    repository = None if task is not None else event.repository.casefold()
    active = None
    error = None
    if config.review is None:
        error = 'a seção [review] não está configurada'
    elif (
        active := db.execute(
            """SELECT effect_id, type, state, task_id, requester FROM read_threads
               WHERE (task_id = ? OR (task_id IS NULL AND repository = ? AND pr_number = ?))
               AND type = 'review' AND state IN ('pending', 'running') AND pr_closed_at IS NULL""",
            (task_id, repository, event.number),
        ).fetchone()
    ) and not _pending_ci_review(active, config):
        error = (
            'uma revisão desta tarefa ainda está em andamento'
            if task
            else 'uma revisão deste PR ainda está em andamento'
        )
    elif task is not None and commit is None:
        error = 'a tarefa ainda não tem commit entregue registrado'
    if error:
        if task is None:
            effect_id = refuse_pr_review(db, event.number, event.conversation_url, event.identity, error)
        else:
            effect_id = publication.enqueue(
                db,
                task_id,
                'comment',
                f'read:review:refused:{event.identity}',
                {'number': event.number, 'body': f'Não foi iniciada uma nova revisão: {error.capitalize()}.'},
            )
    else:
        focus = bounded_text((focus or '').strip(), 2000) or None
        review = cast(ReviewConfig, config.review)
        settings = publication.read_payload(config, review)
        if active is None:
            effect_id = reserve(
                db,
                task_id,
                'review',
                {'commit': commit, 'review': settings},
                event.number,
                repository=repository,
                requester=event.author,
                focus=focus,
                key=f'read:review:spawn:{event.identity}',
            )
        else:
            effect_id = active['effect_id']
            db.execute(
                'UPDATE read_threads SET requester = ?, focus = ?, commit_sha = ? WHERE effect_id = ?',
                (event.author, focus, commit, effect_id),
            )
            effects.set_payload(db, effect_id, json.dumps(settings, ensure_ascii=False))
    db.execute('INSERT INTO effect_triggers VALUES (?, ?)', (event.identity, effect_id))


def reserve(
    db: Connection,
    task_id: str | None,
    kind: str,
    payload: JSONObject,
    pr_number: int | None,
    *,
    repository: str | None = None,
    requester: str | None = None,
    focus: str | None = None,
    key: str | None = None,
    previous_id: str | None = None,
) -> str:
    if previous_id is None:
        previous = db.execute(
            """SELECT effect_id FROM read_threads WHERE (task_id = ? OR (task_id IS NULL AND repository = ? AND pr_number = ?))
               AND type = ? AND state = 'completed' ORDER BY rowid DESC LIMIT 1""",
            (task_id, repository, pr_number, kind),
        ).fetchone()
        previous_id = previous[0] if previous else None
    effect_id = publication.enqueue(db, task_id, 'read_spawn', key or f'read:{kind}:spawn', payload['review'])
    db.execute(
        """INSERT INTO read_threads (effect_id, type, task_id, commit_sha, pr_number, state, requester, focus, previous_id, repository)
           VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)""",
        (
            effect_id,
            kind,
            task_id,
            payload['commit'],
            pr_number,
            requester,
            focus,
            previous_id,
            repository,
        ),
    )
    return effect_id


def reserve_review(db: Connection, effect: ReadingRow, receipt: effects.EffectReceipt) -> None:
    payload = json.loads(effect["payload"])
    if "review" in payload:
        number = cast(dict[str, int], receipt)["number"] if effect["kind"] == "pr" else payload["pr_number"]
        reserve(db, effect["task_id"], "review", payload, number)


def reserve_follow_up(db: Connection, effect: ReadingRow, _receipt: effects.EffectReceipt, *, config: Config) -> None:
    review = cast(ReviewConfig, config.review)
    payload = json.loads(effect['payload'])
    commit = payload.get('commit')
    if not commit:
        return
    task_id = effect['task_id']
    previous = db.execute(
        """SELECT review.effect_id, review.commit_sha, tasks.pr_number FROM read_threads AS review
           JOIN tasks ON tasks.id = review.task_id
           WHERE tasks.id = ? AND tasks.pr_number IS NOT NULL AND tasks.closed_at IS NULL
             AND review.type = 'review' AND review.state = 'completed'
             AND NOT EXISTS (SELECT 1 FROM read_threads WHERE task_id = tasks.id
                             AND type = 'review' AND state IN ('pending', 'running'))
             AND NOT EXISTS (
                 SELECT 1 FROM effects AS delivery
                 JOIN effects AS reservation ON reservation.task_id = delivery.task_id
                   AND reservation.dedupe_key = ? || delivery.id
                 WHERE delivery.task_id = tasks.id AND delivery.kind = 'comment' AND delivery.depends_on = ?
             )
           ORDER BY review.rowid DESC LIMIT 1""",
        (task_id, FOLLOW_UP_REVIEW_PREFIX, effect['depends_on']),
    ).fetchone()
    if previous and previous['commit_sha'] != commit and follow_up_count(db, task_id) < review.follow_up_limit:
        reserve(
            db,
            task_id,
            'review',
            {'commit': commit, 'review': publication.read_payload(config, review)},
            previous['pr_number'],
            key=FOLLOW_UP_REVIEW_PREFIX + effect['id'],
            previous_id=previous['effect_id'],
        )


def set_read_thread(db: Connection, effect: ReadingRow, receipt: effects.EffectReceipt) -> None:
    thread_id = cast(str, receipt)
    db.execute(
        "UPDATE read_threads SET thread_id = ?, stop_pending = (state = 'failed') WHERE effect_id = ?",
        (thread_id, effect["id"]),
    )
    db.execute(
        """DELETE FROM thread_observations WHERE reader = 'reading' AND thread_id = ? AND EXISTS (
               SELECT 1 FROM read_threads AS current JOIN read_threads AS previous ON previous.effect_id = current.previous_id
               WHERE current.effect_id = ? AND previous.thread_id = thread_observations.thread_id
           )""",
        (thread_id, effect["id"]),
    )


_READ_EFFECT_REACTIONS: dict[str, effects.EffectReactions] = {
    "read_spawn": {"accepted": (set_read_thread,), "failed": ()}
}


def finish(
    db: Connection,
    reading: ReadingRow,
    config: Config,
    *,
    result: JSONObject | str | None = None,
    error: str | None = None,
) -> str | None:
    with db:
        changed = db.execute(
            '''UPDATE read_threads SET state = ?, result = ?, error = ?, stop_pending = (thread_id IS NOT NULL AND ? IS NOT NULL)
               WHERE effect_id = ? AND state IN ('pending', 'running')''',
            (
                'failed' if error else 'completed',
                json.dumps(result, ensure_ascii=False) if result is not None else None,
                error,
                error,
                reading['effect_id'],
            ),
        ).rowcount
        if changed:
            _read_type(reading['type']).on_finish(db, reading, config, result, error)
            return 'failed' if error else 'completed'


def _read_type(kind: str) -> ReadType:
    handler = _READ_TYPES.get(kind)
    if handler is None:
        raise SuperagentError('Tipo de thread de leitura desconhecido.')
    return handler()


def collect(db: Connection, reading: ReadingRow, config: Config, now: datetime) -> str | None:
    read_type = _read_type(reading['type'])
    if reading['state'] == 'failed':
        stop(db, reading)
        return
    deadline = datetime.fromisoformat(reading['dispatched_at']) + timedelta(minutes=config.stale_minutes)
    thread_id = reading['thread_id']
    if thread_id is None:
        if now >= deadline:
            return finish(db, reading, config, error='Prazo da revisão vencido; disparo sem recibo.')
        return
    thread = bb.show_thread(thread_id)['thread']
    interactions = bb.pending_interactions(thread_id)
    if thread['status'] == 'error':
        error = 'Thread de leitura em erro.'
    elif interactions and now < deadline and all(_answerable_question(item) for item in interactions):
        for interaction in interactions:
            bb.answer_questions(interaction, thread_id, READING_QUESTION_TEXT)
        return None
    elif interactions:
        error = 'Thread de leitura com interação pendente.'
    else:
        return _collect_turn(db, reading, config, now, deadline, thread_id, read_type)
    return finish(db, reading, config, result=None, error=error)


def _answerable_question(interaction: JSONObject) -> bool:
    return interaction['payload'].get('kind') == 'user_question' and bb.accepts_free_text(interaction)


def _collect_turn(
    db: Connection,
    reading: ReadingRow,
    config: Config,
    now: datetime,
    deadline: datetime,
    thread_id: str,
    read_type: ReadType,
) -> str | None:
    conclude = False
    result = error = None
    reused = thread_id == reading['previous_thread_id']
    for completed, final, effect_ids in bb.turn_events(thread_id):
        if reused and effect_ids[0] != reading['effect_id']:
            continue
        event = cast(JSONObject, completed)
        if event['data'].get('status') != 'completed':
            error = 'O turno da revisão não concluiu com sucesso.'
        elif not isinstance(event.get('createdAt'), (int, float)):
            error = 'Turno da revisão sem instante de conclusão válido.'
        elif event['createdAt'] > deadline.timestamp() * 1000:
            error = 'Prazo da revisão vencido.'
        else:
            conclude, result, error = read_type.collect_result(db, reading, final)
        break
    if conclude or error is not None:
        return finish(db, reading, config, result=result, error=error)
    if now >= deadline:
        return finish(db, reading, config, error='Prazo da revisão vencido.')


def stop(db: Connection, reading: ReadingRow) -> None:
    thread_id = reading['thread_id']
    if bb.show_thread(thread_id)['thread']['status'] != 'idle' or bb.pending_interactions(thread_id):
        bb.stop(thread_id)
    with db:
        db.execute('UPDATE read_threads SET stop_pending = 0 WHERE effect_id = ?', (reading['effect_id'],))


def _pending_ci_review(reading: ReadingRow, config: Config) -> bool:
    return (
        config.review is not None
        and config.review.wait_for_ci
        and reading['type'] == 'review'
        and reading['state'] == 'pending'
        and reading['task_id'] is not None
        and reading['requester'] is None
    )


def _readings(
    db: Connection, config: Config, options: Mapping[str, tuple[ReadSection, tuple[str, bool] | None]]
) -> list[ReadingRow]:
    filters = dict(sql_filter for _, sql_filter in options.values() if sql_filter is not None)
    sql_filters = '\n                              '.join(filters)
    return db.execute(
        f'''SELECT read_threads.*, effects.payload, effects.dedupe_key, triggers.conversation_url,
                                   tasks.last_delivered_commit,
                                   previous.commit_sha AS previous_commit, previous.result AS previous_result,
                                   CASE WHEN previous.pr_closed_at IS NULL THEN previous.thread_id END AS previous_thread_id,
                                   previous_effect.payload AS previous_payload
                            FROM read_threads JOIN effects ON effects.id = read_threads.effect_id
                            LEFT JOIN read_threads AS previous ON previous.effect_id = read_threads.previous_id
                            LEFT JOIN effects AS previous_effect ON previous_effect.id = previous.effect_id
                            LEFT JOIN effect_triggers ON effect_triggers.effect_id = read_threads.effect_id
                            LEFT JOIN triggers ON triggers.identity = effect_triggers.trigger_id
                            LEFT JOIN tasks ON tasks.id = read_threads.task_id
                            LEFT JOIN conversations ON conversations.url = tasks.conversation_url
                            WHERE tasks.closed_at IS NULL AND read_threads.pr_closed_at IS NULL
                              AND lower(COALESCE(conversations.repository, read_threads.repository)) = ?
                              {sql_filters}
                              AND (read_threads.state IN ('pending', 'running') OR read_threads.stop_pending = 1)
                            ORDER BY read_threads.rowid''',
        (config.repository.casefold(), *filters.values()),
    ).fetchall()


def dispatch(
    db: Connection,
    config: Config,
    api: PublicationAPI,
    clock: Callable[[], datetime],
    failures: list[JSONObject],
    *,
    list_threads: Callable[[], Mapping[str, JSONObject]],
    notice_enabled: bool = False,
) -> dict[str, dict[str, int]]:
    options = {kind: handler().dispatch_options(config) for kind, handler in _READ_TYPES.items()}
    counts = {kind: {'dispatched': 0, 'completed': 0, 'failed': 0} for kind in options}
    processed: set[str] = set()
    if config.portrait is not None:
        ci_waiting: set[str] = set()
        if config.review is not None and config.review.wait_for_ci:
            for reading in _readings(db, config, options):
                if not _pending_ci_review(reading, config):
                    continue
                effect_id = reading['effect_id']
                processed.add(effect_id)
                if _dispatch_reading(
                    db, reading, config, api, clock, failures, counts['review'], section=config.review
                ):
                    ci_waiting.add(effect_id)
        investigation.reserve(db, api, clock(), failures, ci_waiting=ci_waiting)
    mode = thread_observations.mode(config.bb.observe, notice_enabled=notice_enabled)
    for reading in _readings(db, config, options):
        if reading['effect_id'] not in processed:
            kind = reading['type']
            observe = reading['state'] == 'running' and reading['thread_id'] is not None and not reading['stop_pending']
            _dispatch_reading(
                db,
                reading,
                config,
                api,
                clock,
                failures,
                counts[kind],
                section=options[kind][0],
                listed=list_threads() if observe and mode == 'list' else None,
                notice=observe and mode == 'notice',
            )
    with db:
        db.execute(
            """DELETE FROM thread_observations WHERE reader = 'reading' AND thread_id NOT IN (
                   SELECT read_threads.thread_id FROM read_threads LEFT JOIN tasks ON tasks.id = read_threads.task_id
                   WHERE read_threads.state = 'running' AND read_threads.thread_id IS NOT NULL
                     AND read_threads.pr_closed_at IS NULL AND tasks.closed_at IS NULL
               )"""
        )
    return counts


def _collect_observed(
    db: Connection, reading: ReadingRow, config: Config, now: datetime, listed: Mapping[str, JSONObject] | None
) -> str | None:
    thread_id = reading['thread_id']
    thread = listed.get(thread_id) if listed is not None else None
    observe = listed is None or thread is not None
    if observe:
        deadline = datetime.fromisoformat(reading['dispatched_at']) + timedelta(minutes=config.stale_minutes)
        observation = db.execute(
            "SELECT status, bb_updated_at, read_at FROM thread_observations WHERE thread_id = ? AND reader = 'reading'",
            (thread_id,),
        ).fetchone()
        if not thread_observations.needs_read(db, observation, thread_id, now, thread=thread, deadline=deadline):
            return None
    pending = thread_observations.invalidate_pending_observation(db, thread, reader='reading')
    try:
        outcome = collect(db, reading, config, now)
    except bb.BBError:
        with db:
            db.execute("DELETE FROM thread_observations WHERE thread_id = ? AND reader = 'reading'", (thread_id,))
        raise
    if not pending and outcome is None and observe:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM read_threads WHERE effect_id = ? AND state = 'running' AND thread_id = ?",
                (reading['effect_id'], thread_id),
            ).fetchone():
                thread_observations.save_observation(db, thread_id, now, reader='reading', thread=thread)
    return outcome


def _dispatch_reading(
    db: Connection,
    reading: ReadingRow,
    config: Config,
    api: PublicationAPI,
    clock: Callable[[], datetime],
    failures: list[JSONObject],
    totals: dict[str, int],
    *,
    section: ReadSection,
    listed: Mapping[str, JSONObject] | None = None,
    notice: bool = False,
) -> bool | None:
    read_type = _read_type(reading['type'])
    try:
        if reading['state'] in ('running', 'failed'):
            now = clock()
            outcome = (
                collect(db, reading, config, now)
                if listed is None and not notice
                else _collect_observed(db, reading, config, now, listed)
            )
            if outcome:
                totals[outcome] += 1
            if outcome == 'failed' and reading['thread_id'] is not None:
                stop(db, reading)
            return
        return _dispatch_pending(db, reading, config, api, clock, totals, section, read_type=read_type)
    except SuperagentError as failure:
        failures.append(
            {
                'task_id': reading['task_id'],
                'thread_id': reading['thread_id'],
                'error': redact(str(failure)),
            }
        )


def _dispatch_pending(
    db: Connection,
    reading: ReadingRow,
    config: Config,
    api: PublicationAPI,
    clock: Callable[[], datetime],
    totals: dict[str, int],
    section: ReadSection,
    *,
    read_type: ReadType,
) -> bool | None:
    if api.blocked_until():
        return
    proceed, pr = read_type.preflight(db, reading, api, clock, section)
    if not proceed:
        return
    payload = json.loads(reading['payload'])
    target = payload.pop('reuse_thread_id', None)
    settings = BBConfig(**payload)
    if not any(machine['name'] == settings.machine and machine['status'] == 'connected' for machine in bb.machines()):
        return
    expected_commit = None
    if _pending_ci_review(reading, config):
        expected_commit = reading['last_delivered_commit']
        if expected_commit is None:
            expected_commit = reading['commit_sha']
        checks = api.check_runs(expected_commit)
        if api.ci_check_blockers(expected_commit, checks=checks) != []:
            return True
        reading = dict(reading, commit_sha=expected_commit, review_checks=checks)
    if reading['type'] == 'review' and (captures := review_captures(db, reading, config)) is not None:
        if captures['scan_status'] == 'pending':
            return
        reading = dict(reading, review_captures=captures)
    prepared = read_type.prepare(db, reading, config, api, settings=settings, payload=payload, target=target, pr=pr)
    if isinstance(prepared, str):
        if finish(db, reading, config, error=prepared):
            totals['failed'] += 1
        return
    if _claim_read(db, reading, clock, payload, prepared, read_type, expected_commit=expected_commit):
        _send_read(db, reading, config, totals, settings, prepared, read_type=read_type)


def _claim_read(
    db: Connection,
    reading: ReadingRow,
    clock: Callable[[], datetime],
    payload: JSONObject,
    prepared: ReadRequest,
    read_type: ReadType,
    *,
    expected_commit: str | None,
) -> bool:
    with db:
        claimed = effects.claim_read(
            db,
            reading['effect_id'],
            clock().isoformat(),
            json.dumps(payload),
            reading['task_id'],
            expected_commit=expected_commit,
        )
        if not claimed:
            return False
        db.execute(
            "UPDATE read_threads SET state = 'running', commit_sha = ?, base_sha = ?, dispatched_at = ? WHERE effect_id = ?",
            (prepared.head, prepared.base, clock().isoformat(), reading['effect_id']),
        )
        read_type.on_claim(db, reading, prepared)
    return True


def _send_read(
    db: Connection,
    reading: ReadingRow,
    config: Config,
    totals: dict[str, int],
    settings: BBConfig,
    prepared: ReadRequest,
    *,
    read_type: ReadType,
) -> None:
    totals['dispatched'] += 1
    effect = db.execute('SELECT * FROM effects WHERE id = ?', (reading['effect_id'],)).fetchone()
    try:
        if prepared.target:
            if prepared.environment is None:
                raise bb.BBError('Thread da revisão anterior indisponível para o envio.')
            bb.terminal(prepared.environment, ['git', 'fetch', 'origin'])
            bb.terminal(prepared.environment, ['git', 'checkout', '--detach', cast(str, prepared.head)])
            bb.tell(
                prepared.target,
                prepared.text,
                plan=False,
                settings=settings,
                permission_mode=config.machines[settings.machine],
            )
            thread_id = prepared.target
        else:
            thread_id = bb.spawn(
                settings,
                settings.machine,
                prepared.title,
                prepared.text,
                base_branch=prepared.base_branch,
                permission_mode=config.machines[settings.machine],
                plan=False,
            )
    except bb.BBError as failure:
        read_type.redact_send_error(failure, prepared)
        disconnected = isinstance(failure, bb.HostDisconnected)
        effects.record_failure(
            db, effect, 'pending' if disconnected else 'uncertain', str(failure), _READ_EFFECT_REACTIONS
        )
        if disconnected:
            with db:
                db.execute(
                    "UPDATE read_threads SET state = 'pending', dispatched_at = NULL WHERE effect_id = ?",
                    (reading['effect_id'],),
                )
                db.execute(
                    "UPDATE memory_requests SET state = 'queued' WHERE effect_id = ?",
                    (reading['effect_id'],),
                )
            totals['dispatched'] -= 1
    else:
        effects.accept(db, effect, thread_id, _READ_EFFECT_REACTIONS)
