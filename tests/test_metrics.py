import json
import sqlite3
from contextlib import closing
from dataclasses import replace

from helpers import UNRECORDED_TOKENS, UNRECORDED_WORKER, drop_worker_columns

from superagent import cli
from superagent.adapters import _bb as bb
from superagent.common._schema import SCHEMA_VERSION
from superagent.common._store import connect
from superagent.dispatch._cycle import dispatch

DAY = '2026-11-18'


def moment(time):
    return f'{DAY}T{time}:00+00:00'


def test_dispatch_records_the_worker_settings_before_spawn(pending_task, config, fake_bb, monkeypatch):
    original_spawn = bb.spawn
    config = replace(config, bb=replace(config.bb, provider='codex', model='worker-model', reasoning_level='high'))

    def stored_settings():
        with closing(sqlite3.connect(pending_task)) as db:
            return db.execute('SELECT ' + ', '.join(UNRECORDED_WORKER) + ' FROM tasks').fetchone()

    def spawn(settings, *args, **kwargs):
        assert stored_settings() == (settings.provider, settings.model, settings.reasoning_level)
        return original_spawn(settings, *args, **kwargs)

    assert stored_settings() == (None, None, None)
    monkeypatch.setattr(bb, 'spawn', spawn)
    dispatch(config, pending_task)
    (call,) = fake_bb.calls(['thread', 'spawn'])
    for flag, value in (('--provider', 'codex'), ('--model', 'worker-model'), ('--reasoning-level', 'high')):
        assert call['args'][call['args'].index(flag) + 1] == value

    dispatch(replace(config, bb=replace(config.bb, model='new-model', reasoning_level=None)), pending_task)
    assert fake_bb.calls(['thread', 'spawn']) == [call]
    assert stored_settings() == ('codex', 'worker-model', 'high')


def test_worker_migration_preserves_existing_tasks(pending_task):
    tables = ('tasks', 'effects', 'effect_triggers', 'triggers', 'conversations')

    def snapshot(db):
        return {table: [tuple(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid')] for table in tables}

    with closing(sqlite3.connect(pending_task)) as db, db:
        db.execute("UPDATE tasks SET thread_id = 'thr_legacy', last_delivered_commit = 'old-commit'")
        db.execute("UPDATE effects SET state = 'accepted', receipt = 'thr_legacy' WHERE kind = 'spawn'")
        drop_worker_columns(db)
        db.execute('PRAGMA user_version = 48')
        before = snapshot(db)
    assert all(before.values())

    with closing(connect(pending_task)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert snapshot(db) == before | {
            'tasks': [before['tasks'][0] + tuple((UNRECORDED_WORKER | UNRECORDED_TOKENS).values())]
        }


def expected_token_usage(count=0, values=(None,) * 5):
    return {
        'tasks_with_usage': count,
        'mean': dict(zip(('total', 'output', 'cache_read', 'cache_write', 'input'), values, strict=True)),
    }


def expected_group(tasks, plans, medians, review, rework, *, worker_tokens=None, review_tokens=None):
    mean_revisions, revised = plans
    first_plan, first_delivery, merge = medians
    reviewed, approved, failed, classes = review
    deliveries, comments, ci, conflicts = rework
    return {
        'tasks': tasks,
        'plans': {'mean_revisions': mean_revisions, 'tasks_with_multiple_revisions': revised},
        'median_minutes': {
            'creation_to_first_plan': first_plan,
            'approval_to_first_delivery': first_delivery,
            'creation_to_merge': merge,
        },
        'first_automatic_review': {
            'tasks_with_review': reviewed,
            'approved': approved,
            'failed': failed,
            'findings_by_class': dict(
                zip(('bug', 'missing_test', 'unnecessary_code', 'preference'), classes, strict=True)
            )
            | {'weakened_guardrail': 0},
        },
        'rework': {
            'mean_deliveries': deliveries,
            'mean_person_comments': comments,
            'mean_ci_failures': ci,
            'mean_conflicts': conflicts,
        },
        'tokens': {
            'worker': worker_tokens if worker_tokens is not None else expected_token_usage(),
            'first_automatic_review': review_tokens if review_tokens is not None else expected_token_usage(),
        },
    }


def test_metrics_counts_period_per_repository_and_worker(database, router_file, capsys):
    router_file.write_text(router_file.read_text() + '\n[repositories."owner/other"]\nproject = "other"\n')
    worker_a = ('codex', 'model-one', 'high')
    worker_b = ('claude-code', 'model-two', None)
    no_worker = (None, None, None)
    with closing(connect(database)) as db, db:

        def trigger(identity, kind, url, time, *, task=None, author='Alice', ignored=None, external_id=1):
            db.execute(
                """INSERT INTO triggers (identity, kind, external_id, conversation_url, author, title, body,
                                         created_at, decision, reason, task_id)
                   VALUES (?, ?, ?, ?, ?, 'Pedido', '', ?, ?, ?, ?)""",
                (identity, kind, external_id, url, author, time, 'ignored' if ignored else 'candidate', ignored, task),
            )

        for task, repository, number, pr, created, closed, reason, worker in (
            ('a', 'Owner/Project', 1, 71, moment('00:00'), moment('06:00'), 'merged', worker_a),
            ('b', 'owner/project', 2, None, '2026-11-17T23:00:00+00:00', moment('03:00'), 'merged', worker_a),
            (
                'legacy',
                'owner/project',
                3,
                None,
                '2026-11-17T23:59:59.999999Z',
                moment('04:00'),
                'issue_closed',
                no_worker,
            ),
            ('c', 'owner/project', 4, 72, moment('02:00'), moment('05:00'), 'merged', worker_b),
            ('outside', 'owner/project', 5, 73, moment('04:00'), '2026-11-19T00:00:00+00:00', 'merged', worker_a),
            ('other', 'owner/other', 6, 71, moment('01:00'), moment('02:00'), 'closed', worker_b),
        ):
            db.execute(
                'INSERT INTO conversations (url, repository, number) VALUES (?, ?, ?)', (task, repository, number)
            )
            trigger(f'origin:{task}', 'issue', task, created)
            db.execute(
                """INSERT INTO tasks (id, conversation_url, trigger_id, created_at, closed_at, closed_reason, pr_number,
                                      worker_provider, worker_model, worker_reasoning_level)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (task, task, f'origin:{task}', created, closed, reason, pr, *worker),
            )
        db.executemany(
            """UPDATE tasks SET thread_total_tokens = ?, thread_output_tokens = ?, thread_cache_read_tokens = ?, thread_cache_write_tokens = ?,
                                thread_input_tokens = ?, thread_reasoning_output_tokens = 0 WHERE id = ?""",
            ((100, 10, 70, 0, 90, 'a'), (200, 40, 120, 6, 160, 'b')),
        )

        def effect(task, key, time, *, kind='comment', state='accepted', payload=None):
            effect_id = f'{task}:{key}'
            db.execute(
                """INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, payload, dedupe_key)
                   VALUES (?, ?, ?, ?, '', ?, ?, ?, ?)""",
                (effect_id, task, kind, state, moment('00:00'), time, json.dumps(payload), key),
            )
            return effect_id

        for task, revision, approval in (
            ('a', 1, moment('00:25')),
            ('a', 2, moment('01:00')),
            ('b', 1, '2026-11-17T23:20:00Z'),
            ('c', 1, moment('03:00')),
            ('legacy', 1, None),
            ('outside', 1, moment('04:30')),
        ):
            db.execute(
                """INSERT INTO plan_revisions (task_id, revision, interaction_id, plan, approval_state, approval_requested_at)
                   VALUES (?, ?, ?, 'Plano', ?, ?)""",
                (task, revision, f'interaction:{task}:{revision}', 'accepted' if approval else None, approval),
            )
        effect('a', 'plan:1', moment('00:10'), state='pending')
        effect('a', 'plan:1:destination:71', moment('00:20'))
        effect('a', 'plan:2', moment('00:55'))
        effect('b', 'plan:1', '2026-11-17T23:10:00Z')
        effect('c', 'plan:1', moment('02:40'))
        effect('legacy', 'plan:1', moment('00:10'), state='pending')
        effect('outside', 'plan:1', moment('04:20'))

        effect('a', 'pr:alpha', moment('01:15'), kind='pr', payload={'commit': 'alpha', 'revision': 2})
        effect('a', 'turn:9', moment('01:31'), payload={'commit': 'alpha', 'revision': 2})
        effect('a', 'turn:9:destination:71', moment('01:30'), payload={'commit': 'alpha', 'revision': 2})
        effect('a', 'turn:10', moment('03:00'), payload={'commit': 'beta', 'revision': 2})
        effect('a', 'turn:11', moment('03:30'), payload={'body': 'Sem alteração'})
        effect('a', 'turn:12', moment('04:00'), state='uncertain', payload={'commit': 'gamma', 'revision': 2})
        effect('b', 'delivery:1', moment('01:00'), payload={'commit': 'epsilon', 'revision': 1})
        effect('c', 'delivery:1', moment('03:50'), payload={'commit': 'delta', 'revision': 1})

        for url, repository in (('pr-a', 'owner/project'), ('pr-other', 'owner/other')):
            db.execute(
                'INSERT INTO conversations (url, repository, number, is_pull_request) VALUES (?, ?, 71, 1)',
                (url, repository),
            )
        trigger('before', 'comment', 'a', moment('01:29'))
        for version in ('original', 'first-edit', 'second-edit'):
            trigger(f'between-destinations:{version}', 'comment', 'a', f'{DAY}T01:30:30+00:00', external_id=42)
        trigger('review-on-pr', 'review', 'pr-a', moment('02:00'), external_id=42)
        trigger('page-message', 'page_message', 'a', moment('03:00'), external_id=0)
        trigger('second-page-message', 'page_message', 'a', moment('03:05'), external_id=0)
        trigger('agent', 'pr_comment', 'pr-a', moment('02:10'), author='ROBOT')
        trigger('ignored', 'review_comment', 'pr-a', moment('03:15'), ignored='author')
        trigger('after-close', 'comment', 'a', moment('06:01'))
        trigger('other-comment', 'comment', 'pr-other', moment('02:00'))
        trigger('ci-a', 'ci_failure', 'pr-a', moment('02:30'), task='a')
        trigger('ci-a-again', 'ci_failure', 'pr-a', moment('03:30'), task='a')
        trigger('conflict-a', 'pr_conflict', 'pr-a', moment('02:30'), task='a')
        trigger('ci-other', 'ci_failure', 'pr-other', moment('01:30'), task='other')

        for task, key, requester, state, verdict, findings in (
            ('a', 'manual', 'Alice', 'completed', 'approve', ()),
            (
                'a',
                'auto',
                None,
                'completed',
                'changes',
                ('bug', 'bug', 'missing_test', 'unnecessary_code', 'preference'),
            ),
            ('a', 'later', None, 'completed', 'approve', ()),
            ('b', 'auto', None, 'failed', None, ()),
            ('c', 'auto', None, 'completed', 'approve', ()),
            ('outside', 'auto', None, 'completed', 'approve', ()),
        ):
            effect_id = effect(task, f'read:{key}:spawn', moment('02:00'), kind='read_spawn')
            result = {'verdict': verdict, 'findings': [{'class': entry} for entry in findings], 'suggestions': []}
            db.execute(
                """INSERT INTO read_threads (effect_id, type, task_id, commit_sha, pr_number, state, requester, result)
                   VALUES (?, 'review', ?, 'reviewed-commit', 71, ?, ?, ?)""",
                (effect_id, task, state, requester, json.dumps(result) if verdict else None),
            )
        db.executemany(
            """UPDATE read_threads SET thread_total_tokens = ?, thread_output_tokens = ?, thread_cache_read_tokens = ?, thread_cache_write_tokens = ?,
                                       thread_input_tokens = ?, thread_reasoning_output_tokens = 0 WHERE effect_id = ?""",
            (
                (1000, 100, 500, 1, 900, 'a:read:manual:spawn'),
                (50, 10, 30, 2, 40, 'a:read:auto:spawn'),
                (2000, 200, 600, 3, 1800, 'a:read:later:spawn'),
                (150, 20, 80, 8, 130, 'c:read:auto:spawn'),
            ),
        )

        effect('a', 'push:rejected', moment('05:00'), kind='push', state='rejected')
        effect('outside', 'tell:inflight', moment('04:20'), kind='tell', state='inflight')
        effect('outside', 'tell:uncertain', '2026-11-19T00:00:00+00:00', kind='tell', state='uncertain')
        effect(
            None,
            '/issues/6/reactions',
            moment('01:10'),
            kind='reaction',
            state='rejected',
            payload={'repository': 'owner/other'},
        )
        warning = effect('a', 'watchdog:pending_plan', moment('04:10'))
        thread_warning = effect('b', 'watchdog:thread_error', moment('02:50'))
        db.executemany(
            'INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, details, effect_id) VALUES (?, ?, ?, ?, ?)',
            (
                ('outside', 'thread_error', moment('04:10'), '{}', None),
                ('b', 'thread_error', moment('02:30'), '{}', thread_warning),
                ('a', 'pending_plan', '2026-11-17T23:50:00+00:00', '{}', warning),
                ('other', 'pending_plan', moment('01:20'), '{}', None),
            ),
        )

        db.executemany(
            """INSERT INTO router_decisions (id, conversation_url, action, model, created_at, reason, question, error,
                                             input_tokens, output_tokens)
               VALUES (?, ?, ?, 'model', ?, ?, ?, ?, ?, ?)""",
            (
                ('start', 'a', 'start_task', moment('00:20'), 'Pedido', None, None, 4004, 500),
                ('invalid', 'b', 'invalid', moment('01:00'), None, None, 'Saída inválida', None, 200),
                ('ignore', 'a', 'ignore', moment('01:00'), 'Duplicado', None, None, 2004, None),
                ('ask', 'other', 'ask', moment('01:00'), 'Ambíguo', 'Qual?', None, 100, 40),
                ('end', 'a', 'ignore', '2026-11-19T00:00:00Z', 'Depois', None, None, 3000, 400),
            ),
        )
        db.execute(
            """INSERT INTO router_failures (id, conversation_url, model, created_at, error, input_tokens, output_tokens)
               VALUES ('fail', 'a', 'model', ?, 'Falha de execução', 1000, 20)""",
            (moment('01:00'),),
        )

    args = [
        'metrics',
        '--config',
        str(router_file),
        '--database',
        str(database),
        '--since',
        DAY,
        '--until',
        '2026-11-18T21:00:00-03:00',
    ]
    assert cli.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert set(result) == {'owner/project', 'owner/other'}
    main = result['owner/project']
    assert main['volume'] == {'created': 3, 'closed': {'merged': 3, 'closed': 1}}
    worker_usage = expected_token_usage(2, (150, 25, 95, 3, 125))
    assert main['tasks']['total'] == expected_group(
        4,
        (1.25, 1),
        (20, 50, 240),
        (3, 1, 1, (2, 1, 1, 1)),
        (1, 4 / 3, 0.5, 0.25),
        worker_tokens=worker_usage,
        review_tokens=expected_token_usage(2, (100, 15, 55, 5, 85)),
    )
    workers = {(row['provider'], row['model'], row['reasoning_level']): row for row in main['tasks']['by_worker']}
    assert set(workers) == {worker_a, worker_b, no_worker}
    for worker, expected in (
        (
            worker_a,
            expected_group(
                2,
                (1.5, 1),
                (15, 65, 300),
                (2, 0, 1, (2, 1, 1, 1)),
                (1.5, 2, 1, 0.5),
                worker_tokens=worker_usage,
                review_tokens=expected_token_usage(1, (50, 10, 30, 2, 40)),
            ),
        ),
        (
            worker_b,
            expected_group(
                1,
                (1, 0),
                (40, 50, 180),
                (1, 1, 0, (0, 0, 0, 0)),
                (1, 0, 0, 0),
                review_tokens=expected_token_usage(1, (150, 20, 80, 8, 130)),
            ),
        ),
        (no_worker, expected_group(1, (1, 0), (None, None, None), (0, 0, 0, (0, 0, 0, 0)), (0, None, 0, 0))),
    ):
        assert workers[worker] == dict(zip(('provider', 'model', 'reasoning_level'), worker, strict=True)) | expected
    assert {
        reason: counts for reason, counts in main['health']['watchdog_by_reason'].items() if any(counts.values())
    } == {
        'thread_error': {'occurrences': 2, 'warnings': 1},
    }
    assert {
        state: {kind: count for kind, count in kinds.items() if count}
        for state, kinds in main['health']['effects_by_state_and_kind'].items()
    } == {'uncertain': {'comment': 1}, 'rejected': {'push': 1}}
    assert main['router'] == {
        'decisions_by_action': {'start_task': 1, 'ask': 0, 'ignore': 1, 'invalid': 1},
        'failures': 2,
        'input_tokens': 7008,
        'output_tokens': 720,
        'estimated_cost_usd': 0.001061,
    }

    other = result['owner/other']
    assert other['volume'] == {'created': 1, 'closed': {'merged': 0, 'closed': 1}}
    other_total = expected_group(1, (0, 0), (None, None, None), (0, 0, 0, (0, 0, 0, 0)), (0, None, 1, 0))
    assert other['tasks'] == {
        'total': other_total,
        'portrait': expected_group(0, (None, 0), (None, None, None), (0, 0, 0, (0, 0, 0, 0)), (None, None, None, None)),
        'by_worker': [{'provider': 'claude-code', 'model': 'model-two', 'reasoning_level': None, **other_total}],
    }
    assert {
        reason: counts for reason, counts in other['health']['watchdog_by_reason'].items() if any(counts.values())
    } == {
        'pending_plan': {'occurrences': 1, 'warnings': 0},
    }
    assert {
        state: {kind: count for kind, count in kinds.items() if count}
        for state, kinds in other['health']['effects_by_state_and_kind'].items()
    } == {'uncertain': {}, 'rejected': {'reaction': 1}}
    assert other['router'] == {
        'decisions_by_action': {'start_task': 0, 'ask': 1, 'ignore': 0, 'invalid': 0},
        'failures': 0,
        'input_tokens': 100,
        'output_tokens': 40,
        'estimated_cost_usd': 0.00003,
    }
    assert cli.main([*args, '--repository', 'OWNER/OTHER']) == 0
    assert json.loads(capsys.readouterr().out) == {'owner/other': other}


def test_metrics_counts_weakened_guardrail(pending_task, config_file, capsys):
    with closing(connect(pending_task)) as db, db:
        db.execute("UPDATE tasks SET closed_at = ?, closed_reason = 'merged', pr_number = 71", (moment('06:00'),))
        db.execute(
            """INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at)
               SELECT 'review', id, 'read_spawn', 'accepted', '', ?, ? FROM tasks""",
            (moment('01:00'), moment('02:00')),
        )
        result = {'verdict': 'changes', 'findings': [{'class': 'weakened_guardrail'}], 'suggestions': []}
        db.execute(
            """INSERT INTO read_threads (effect_id, type, task_id, commit_sha, pr_number, state, result)
               SELECT 'review', 'review', id, 'reviewed-commit', pr_number, 'completed', ? FROM tasks""",
            (json.dumps(result),),
        )

    args = ['metrics', '--config', str(config_file), '--database', str(pending_task), '--since', DAY]
    assert cli.main([*args, '--until', '2026-11-19']) == 0
    totals = json.loads(capsys.readouterr().out)['owner/project']['tasks']['total']
    assert totals['first_automatic_review']['findings_by_class'] == {
        'bug': 0,
        'missing_test': 0,
        'unnecessary_code': 0,
        'weakened_guardrail': 1,
        'preference': 0,
    }


def test_metrics_empty_period_has_zero_counts_and_null_measures(pending_task, config_file, capsys):
    assert (
        cli.main(
            [
                'metrics',
                '--config',
                str(config_file),
                '--database',
                str(pending_task),
                '--since',
                '2000-01-01T00:00:00',
                '--until',
                '2000-01-02',
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)['owner/project']
    assert result['volume'] == {'created': 0, 'closed': {'merged': 0, 'closed': 0}}
    assert result['tasks'] == {
        'total': expected_group(0, (None, 0), (None, None, None), (0, 0, 0, (0, 0, 0, 0)), (None, None, None, None)),
        'portrait': expected_group(0, (None, 0), (None, None, None), (0, 0, 0, (0, 0, 0, 0)), (None, None, None, None)),
        'by_worker': [],
    }
    assert result['health']['watchdog_by_reason'] == dict.fromkeys(
        (
            'thread_error',
            'pending_command',
            'uncertain_effect',
            'pending_plan',
            'stale_pr',
            'pr_head_diverged',
            'awaiting_reply',
            'long_turn',
        ),
        {'occurrences': 0, 'warnings': 0},
    )
    assert result['health']['effects_by_state_and_kind'] == {
        state: dict.fromkeys(
            ('spawn', 'tell', 'comment', 'push', 'pr', 'read_spawn', 'reaction', 'issue', 'merge', 'update_branch'), 0
        )
        for state in ('uncertain', 'rejected')
    }
    assert result['router'] == {
        'decisions_by_action': {'start_task': 0, 'ask': 0, 'ignore': 0, 'invalid': 0},
        'failures': 0,
        'input_tokens': 0,
        'output_tokens': 0,
        'estimated_cost_usd': 0,
    }


def test_metrics_reads_without_writing_or_calling_services(
    pending_task, config_file, fake_bb, fake_github, monkeypatch, capsys
):
    before = pending_task.read_bytes(), pending_task.stat().st_mtime_ns
    original_connect = sqlite3.connect
    connections = []

    def open_read_only(path, **kwargs):
        assert path == pending_task.resolve().as_uri() + '?mode=ro'
        assert kwargs == {'uri': True}
        connections.append(path)
        return original_connect(path, **kwargs)

    monkeypatch.delenv('SUPERAGENT_GITHUB_TOKEN', raising=False)
    monkeypatch.setattr(sqlite3, 'connect', open_read_only)
    assert (
        cli.main(['metrics', '--config', str(config_file), '--database', str(pending_task), '--since', '2000-01-01'])
        == 0
    )
    assert json.loads(capsys.readouterr().out)['owner/project']['volume']['created'] == 1
    assert len(connections) == 1
    assert (pending_task.read_bytes(), pending_task.stat().st_mtime_ns) == before
    assert fake_bb.calls() == fake_github.calls == fake_github.oauth_calls == []


def test_metrics_counts_merge_events_by_repository_and_state_timestamp(database, config_file, capsys, monkeypatch):
    config_text = (
        config_file.read_text() + '\n[repositories."owner/other"]\nproject = "other"\nmerge_policy = "report"\n'
    )
    config_file.write_text('merge_policy = "merge"\n' + config_text)
    created = '2026-11-17T23:00:00+00:00'
    with closing(connect(database)) as db, db:
        for task, repository in [('main', 'Owner/Project'), ('other', 'owner/other')]:
            db.execute('INSERT INTO conversations (url, repository, number) VALUES (?, ?, 1)', (task, repository))
            db.execute(
                """INSERT INTO triggers (identity, kind, external_id, conversation_url, author,
                                         title, body, created_at, decision)
                   VALUES (?, 'issue', 1, ?, 'Alice', 'Pedido', '', ?, 'candidate')""",
                (task, task, created),
            )
            db.execute(
                """INSERT INTO tasks (id, conversation_url, trigger_id, created_at)
                   VALUES (?, ?, ?, ?)""",
                (task, task, task, created),
            )

        comments = [
            ('all', 'main', 'accepted', moment('00:00'), []),
            ('mixed', 'main', 'accepted', moment('01:00'), ['review', 'base']),
            ('failed', 'main', 'accepted', moment('02:00'), 'not_evaluated'),
            ('uncertain', 'main', 'uncertain', moment('04:00'), ['ci']),
            ('legacy', 'main', 'accepted', moment('04:00'), None),
            ('later-merge-review', 'main', 'accepted', created, []),
            ('later-refusal-review', 'main', 'accepted', created, []),
            ('later-failure', 'main', 'accepted', moment('07:00'), 'not_evaluated'),
            ('other', 'other', 'accepted', moment('02:00'), ['ci', 'guardrails', 'suppressions']),
        ]
        db.executemany(
            """INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, payload, dedupe_key)
               VALUES (?, ?, 'comment', ?, '', ?, ?, ?, ?)""",
            [
                (
                    effect,
                    task,
                    state,
                    created,
                    accepted,
                    json.dumps(
                        {'body': '## Condições do merge pelo núcleo\n\nResultado: 5 de 5 condições atendidas.'}
                        if evaluation is None
                        else {'merge_evaluation': evaluation}
                    ),
                    f'read:review:comment:{effect}',
                )
                for effect, task, state, accepted, evaluation in comments
            ],
        )
        db.executemany(
            """INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, payload, depends_on)
               VALUES (?, 'main', 'merge', ?, '', ?, ?, '{}', ?)""",
            [
                ('merge', 'accepted', moment('00:00'), moment('03:00'), 'all'),
                ('later-merge', 'accepted', created, moment('06:00'), 'later-merge-review'),
                ('later-refusal', 'rejected', created, moment('06:00'), 'later-refusal-review'),
                ('uncertain-merge', 'uncertain', created, moment('02:00'), 'later-merge-review'),
            ],
        )

    monkeypatch.delenv('SUPERAGENT_GITHUB_TOKEN', raising=False)
    args = ['metrics', '--config', str(config_file), '--database', str(database)]

    def measure(since, until, *extra):
        assert cli.main([*args, '--since', moment(since), '--until', moment(until), *extra]) == 0
        return {name: report['merge'] for name, report in json.loads(capsys.readouterr().out).items()}

    zero = {
        'evaluations': 0,
        'all_met': 0,
        'failed': {'ci': 0, 'review': 0, 'guardrails': 0, 'suppressions': 0, 'base': 0},
        'not_evaluated': 0,
        'merged': 0,
        'refused': 0,
    }
    assert measure('00:00', '06:00') == {
        'owner/project': zero
        | {
            'evaluations': 2,
            'all_met': 1,
            'failed': zero['failed'] | {'review': 1, 'base': 1},
            'not_evaluated': 1,
            'merged': 1,
        },
        'owner/other': zero
        | {'evaluations': 1, 'failed': zero['failed'] | {'ci': 1, 'guardrails': 1, 'suppressions': 1}},
    }
    assert measure('06:00', '07:00', '--repository', 'OWNER/PROJECT') == {
        'owner/project': zero | {'merged': 1, 'refused': 1}
    }
    assert measure('07:00', '08:00') == {'owner/project': zero | {'not_evaluated': 1}, 'owner/other': zero}
    assert measure('08:00', '09:00') == {'owner/project': zero, 'owner/other': zero}
    config_file.write_text(config_text)
    assert measure('00:00', '08:00', '--repository', 'owner/project') == {'owner/project': zero}
