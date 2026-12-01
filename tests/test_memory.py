import asyncio
import builtins
import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
from conftest import comment, restore_v16_plans, rows
from helpers import CYCLE, MODEL, PRFeed, close, decision, drop_worker_columns, issue, other_issue, turns
from langchain_core.messages import AIMessage, ToolMessage
from test_pr_followup import inline, pr_comment, review
from test_router_agent import ScriptedModel, output

import superagent.common._schema as schema
import superagent.common._store as store
from superagent import cli
from superagent.common._config import NotesConfig, SuperagentError
from superagent.common._usage import InvalidMemoryOutput, daily_calls
from superagent.dispatch._cycle import dispatch, recover
from superagent.intake._ingest import ingest
from superagent.memory._loose_notes import forget, list_notes
from superagent.router_model import _agent as router_agent
from superagent.triage._route import conversation_context, route


def memory_route(config, database, remember=lambda *_: [], **kwargs):
    return route(
        config, database, decide=lambda *_: decision('ignore'), remember=remember, clock=lambda: CYCLE, **kwargs
    )


def add_task(config, database, run_cycle, number=8):
    run_cycle([dict(other_issue(number), body='@robot outro pedido')], selected_config=config)
    dispatch(config, database)
    return rows(database, 'tasks')[-1]['id']


@pytest.mark.parametrize('reason', ['merged', 'closed'])
def test_closed_once_and_context(router_worker, database, fake_bb, run_cycle, reason):
    turns(fake_bb, 'Usamos pytest para validar mudanças.')
    dispatch(router_worker, database)
    memory_route(router_worker, database, summarize=lambda *_: {'summary': 'Resumo publicado'})
    dispatch(router_worker, database)
    feed = PRFeed()
    feed.comments = [
        comment(id=900, body='Preferimos pytest.'),
        dict(pr_comment(id=901, user={'login': 'ROBOT'}), body='Mantive pytest.'),
        dict(pr_comment(id=902, user={'login': 'mallory'}), body='PROIBIDO'),
    ]
    feed.inline = [inline()]
    feed.reviews = {12: [review()]}
    ingest(router_worker, database, transport=feed.transport, clock=lambda: CYCLE + timedelta(hours=1))
    feed.states = {12: {'state': 'closed', 'merged': reason == 'merged'}}
    ingest(router_worker, database, transport=feed.transport, clock=lambda: CYCLE + timedelta(hours=2))
    contexts = []
    for _ in range(3):
        memory_route(
            router_worker, database, lambda model, context: contexts.append((model, context)) or ['Use pytest.']
        )
    assert len(contexts) == 1
    model, context = contexts[0]
    assert model == MODEL and context['closed_reason'] == reason
    assert context['summaries'] == [{'turn_seq': 4, 'summary': 'Resumo publicado'}]
    assert context['existing_notes'] == []
    assert 'notes' not in context
    bodies = [event['body'] for event in context['events']]
    assert 'Preferimos pytest.' in bodies and 'Mantive pytest.' in bodies and 'PROIBIDO' not in bodies
    assert {'review', 'review_comment', 'pr_comment'} <= {event['kind'] for event in context['events']}
    (note,) = rows(database, 'repository_notes')
    (task,) = rows(database, 'tasks')
    assert note['repository'] == 'owner/project' and note['task_id'] == task['id']
    assert note['text'] == 'Use pytest.' and note['created_at'] == CYCLE.isoformat()
    (call,) = rows(database, 'memory_calls')
    assert call['state'] == 'done' and call['model'] == MODEL and call['attempted_at'] == CYCLE.isoformat()
    assert json.loads(call['accepted']) == [{'id': note['id'], 'text': 'Use pytest.'}]


@pytest.mark.parametrize('notes_enabled', [False, True])
def test_closed_task_memory_depends_on_notes_config(router_worker, database, notes_enabled):
    close(database)
    config = replace(router_worker, notes=NotesConfig('codex', 'notes-model', 3) if notes_enabled else None)
    contexts = []
    result = memory_route(config, database, lambda _, context: contexts.append(context) or ['Use pytest.'])
    expected = int(not notes_enabled)
    assert len(contexts) == len(rows(database, 'memory_calls')) == len(list_notes(database)) == expected
    assert result['notes_written'] == expected
    assert result['notes_evicted'] == 0 and result['memory_failed'] == []


def test_open_task_no_call(router_worker, database):
    result = memory_route(router_worker, database, lambda *_: pytest.fail('Tarefa aberta'))
    assert result['notes_evicted'] == 0
    assert rows(database, 'memory_calls') == rows(database, 'repository_notes') == []


def test_empty_is_processed(router_worker, database):
    close(database)
    memory_route(router_worker, database)
    memory_route(router_worker, database, lambda *_: pytest.fail('Lista vazia já processada'))
    assert rows(database, 'memory_calls')[0]['state'] == 'done'
    assert list_notes(database) == []


@pytest.mark.parametrize(
    'values,reasons,expected',
    [
        ([' CONVENÇÃO ', ' '], ['nota duplicada', 'nota vazia'], {'Convenção'}),
        (['Nova', 'nova'], ['nota duplicada'], {'Convenção', 'Nova'}),
    ],
)
def test_note_deduplication_and_audit(router_worker, database, run_cycle, values, reasons, expected):
    close(database)
    memory_route(router_worker, database, lambda *_: ['Convenção'])
    add_task(router_worker, database, run_cycle)
    close(database)
    memory_route(router_worker, database, lambda *_: values)
    assert {note['text'] for note in list_notes(database)} == expected
    call = rows(database, 'memory_calls')[-1]
    assert [discarded_note['reason'] for discarded_note in json.loads(call['discarded'])] == reasons
    assert len(json.loads(call['accepted'])) == len(expected) - 1


def test_third_note_discarded_and_long_note_marked(router_worker, database):
    close(database)
    memory_route(router_worker, database, lambda *_: ['x' * 600, 'Nova', 'Excedente'])
    marker = '\n[texto cortado pelo limite do router]'
    cut = 'x' * (500 - len(marker)) + marker
    assert {note['text'] for note in list_notes(database)} == {cut, 'Nova'}
    (call,) = rows(database, 'memory_calls')
    assert [accepted_note['text'] for accepted_note in json.loads(call['accepted'])] == [cut, 'Nova']
    assert json.loads(call['discarded']) == [
        {'text': cut, 'reason': 'texto cortado pelo limite de 500 caracteres'},
        {'text': 'Excedente', 'reason': 'limite por chamada'},
    ]


@pytest.mark.parametrize('oldest_date,evicted_ids', [('2025-01-01', {'0', '1'}), ('2024-01-01', {'0', '99'})])
def test_repository_retention(router_worker, database, oldest_date, evicted_ids):
    task = rows(database, 'tasks')[0]['id']
    with sqlite3.connect(database) as db:
        for i in range(100):
            db.execute(
                'INSERT INTO repository_notes VALUES (?, ?, ?, ?, ?)',
                (str(i), 'owner/project', f'Nota {i}', task, oldest_date if i == 99 else '2025-01-01'),
            )
        db.execute(
            'INSERT INTO repository_notes VALUES (?, ?, ?, ?, ?)', ('other', 'other/repo', 'Outra', task, '2024')
        )
    close(database)
    result = memory_route(router_worker, database, lambda *_: ['Nova', 'Segunda'])
    notes = list_notes(database)
    assert len(notes) == 101
    (call,) = rows(database, 'memory_calls')
    assert {note['id'] for note in notes} == (
        {str(i) for i in range(100)} - evicted_ids
        | {'other'}
        | {accepted_note['id'] for accepted_note in json.loads(call['accepted'])}
    )
    assert {accepted_note['text'] for accepted_note in json.loads(call['accepted'])} == {'Nova', 'Segunda'}
    assert sorted(json.loads(call['evicted']), key=lambda evicted_note: evicted_note['id']) == [
        {'id': i, 'text': f'Nota {i}', 'created_at': oldest_date if i == '99' else '2025-01-01'}
        for i in sorted(evicted_ids)
    ]
    assert result['notes_written'] == result['notes_evicted'] == 2
    assert rows(database, 'note_deletions') == []
    assert memory_route(router_worker, database)['notes_evicted'] == 0
    assert rows(database, 'memory_calls') == [call]


@pytest.mark.parametrize('count', [0, 97, 98])
def test_no_eviction_at_or_below_limit(router_worker, database, count):
    task = rows(database, 'tasks')[0]['id']
    with sqlite3.connect(database) as db:
        for i in range(count):
            db.execute(
                'INSERT INTO repository_notes VALUES (?, ?, ?, ?, ?)',
                (str(i), 'owner/project', f'Nota {i}', task, '2025-01-01'),
            )
    before = rows(database, 'repository_notes')
    close(database)
    result = memory_route(router_worker, database, lambda *_: ['Nova', 'Segunda'])
    (call,) = rows(database, 'memory_calls')
    assert json.loads(call['evicted']) == []
    assert result['notes_evicted'] == 0 and result['notes_written'] == 2
    assert len(list_notes(database)) == count + 2
    assert rows(database, 'repository_notes')[:count] == before
    assert rows(database, 'note_deletions') == []


def test_evictions_accumulate_per_cycle(router_worker, database, run_cycle):
    first = rows(database, 'tasks')[0]['id']
    second = add_task(router_worker, database, run_cycle)
    with sqlite3.connect(database) as db:
        for i in range(100):
            db.execute(
                'INSERT INTO repository_notes VALUES (?, ?, ?, ?, ?)',
                (str(i), 'owner/project', f'Nota {i}', first, '2025-01-01'),
            )
    close(database)
    result = memory_route(router_worker, database, lambda _, context: [f"Nova {context['task_id']}"])
    calls = rows(database, 'memory_calls')
    assert [call['task_id'] for call in calls] == [first, second]
    assert [json.loads(call['evicted']) for call in calls] == [
        [{'id': str(i), 'text': f'Nota {i}', 'created_at': '2025-01-01'}] for i in range(2)
    ]
    assert result['notes_evicted'] == 2 and len(list_notes(database)) == 100


def test_eviction_and_new_notes_roll_back_if_audit_fails(router_worker, database):
    task = rows(database, 'tasks')[0]['id']
    with sqlite3.connect(database) as db:
        for i in range(100):
            db.execute(
                'INSERT INTO repository_notes VALUES (?, ?, ?, ?, ?)',
                (str(i), 'owner/project', f'Nota {i}', task, '2025-01-01'),
            )
        db.execute('''CREATE TRIGGER fail_memory_audit BEFORE UPDATE OF evicted ON memory_calls
                      BEGIN SELECT RAISE(ABORT, 'audit failed'); END''')
    before = list_notes(database)
    close(database)
    with pytest.raises(sqlite3.IntegrityError, match='audit failed'):
        memory_route(router_worker, database, lambda *_: ['Nova', 'Segunda'])
    assert list_notes(database) == before
    (call,) = rows(database, 'memory_calls')
    assert call['state'] == 'running'
    assert json.loads(call['accepted']) == json.loads(call['evicted']) == []


@pytest.mark.parametrize('database', ['before_reactions'], indirect=True)
def test_v22_migration_preserves_existing_rows(router_worker, database):
    close(database)
    memory_route(router_worker, database, lambda *_: ['Mantida', 'Esquecida'])
    note = next(note for note in list_notes(database) if note['text'] == 'Esquecida')
    forget(router_worker, database, note['id'], 'alice')
    with sqlite3.connect(database) as db:
        db.execute('ALTER TABLE memory_calls DROP COLUMN evicted')
        for column in ('publication_required', 'receipt', 'publication_error'):
            db.execute(f'ALTER TABLE router_failures DROP COLUMN {column}')
        db.execute('DROP TABLE webhook_deliveries')
        db.execute('ALTER TABLE tasks DROP COLUMN pr_read_pending')
        db.execute('ALTER TABLE tasks DROP COLUMN memory')
        db.execute('ALTER TABLE router_decisions DROP COLUMN memory')
        db.execute('DROP TABLE task_records')
        db.execute('DROP TABLE subject_versions')
        db.execute('DROP TABLE read_threads')
        db.execute('ALTER TABLE tasks DROP COLUMN thread_archived_at')
        db.execute('DROP TABLE sessions')
        db.execute('DROP TABLE page_comments')
        db.execute('DROP TABLE task_follows')
        db.execute('DROP TABLE task_visits')
        db.execute('DROP TABLE conversation_links')
        db.execute('DROP TABLE conversation_messages')
        db.execute('DROP TABLE linear_cards')
        db.execute('DROP TABLE memory_requests')
        drop_worker_columns(db)
        db.execute('PRAGMA user_version = 21')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {
            table: ', '.join(['rowid', *(column_info[1] for column_info in db.execute(f'PRAGMA table_info({table})'))])
            for table in tables
        }
        before = {
            table: db.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid').fetchall() for table in tables
        }
    assert all(before[table] for table in ('tasks', 'memory_calls', 'repository_notes', 'note_deletions'))
    for _ in range(2):
        db = store.connect(database)
        try:
            assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
            assert db.execute('PRAGMA foreign_key_check').fetchall() == []
            for table in tables:
                assert [
                    tuple(row) for row in db.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid')
                ] == before[table]
            assert [row['evicted'] for row in db.execute('SELECT evicted FROM memory_calls')] == ['[]']
        finally:
            db.close()


@pytest.mark.parametrize('texts', [[], ['Antiga', 'Recente']])
def test_triage_context_and_read_tool(router_worker, database, run_cycle, monkeypatch, texts):
    close(database)
    memory_route(router_worker, database, lambda *_: texts)
    run_cycle([other_issue()], selected_config=router_worker)
    contexts = []
    model = ScriptedModel(
        responses=[
            AIMessage(content='', tool_calls=[{'name': 'repository_notes', 'args': {}, 'id': 'notes'}]),
            output(decision('ignore')),
        ]
    )
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)

    def decide(name, context):
        contexts.append(context)
        return router_agent.decide(name, context)

    route(router_worker, database, decide=decide)
    assert [note['text'] for note in contexts[0]['notes']] == texts[::-1]
    reply = next(message for message in model.received[-1] if isinstance(message, ToolMessage))
    assert (json.loads(reply.content) if texts else reply.content) == texts[::-1]
    system = model.received[0][0].content
    assert 'não regras' in system and 'Não responda perguntas de status' in system


def test_worker_spawn_recover_and_summary_exclude_notes(router_worker, database, run_cycle, fake_bb):
    close(database)
    memory_route(router_worker, database, lambda *_: ['MEMORIA PRIVADA DO ROUTER'])
    task_id = add_task(router_worker, database, run_cycle)
    spawn = fake_bb.calls(['thread', 'spawn'])[-1]['stdin']
    fake_bb.configure(thread_status='error')
    effect = recover(router_worker, database, task_id, 'alice')
    recovery = json.loads(effect['payload'])['message']
    assert 'MEMORIA PRIVADA DO ROUTER' not in spawn + recovery
    assert 'outro pedido' in spawn and 'outro pedido' in recovery
    dispatch(router_worker, database)
    fake_bb.configure(thread_status='idle', commit_count=0)
    turns(fake_bb, 'Resposta do worker')
    logs = fake_bb.state()['logs']
    fake_bb.configure(logs={'thr_test_2': logs['thr_test_1']})
    dispatch(router_worker, database)
    contexts = []
    memory_route(
        router_worker,
        database,
        summarize=lambda _, summary_context: contexts.append(summary_context) or {'summary': 'Resumo'},
    )
    assert len(contexts) == 1
    assert contexts[0]['worker_final_response'] == 'Resposta do worker'
    assert 'MEMORIA PRIVADA DO ROUTER' not in json.dumps(contexts)


def test_recalled_request_stays_out_of_spawn_summary_and_memory(
    router_config, database, run_cycle, fake_bb, monkeypatch
):
    config = replace(router_config, approval='at_pr')
    other_request = '@robot PEDIDO EXCLUSIVO DA OUTRA TAREFA'
    run_cycle([issue(body=other_request)], selected_config=config)
    dispatch(config, database)
    run_cycle([dict(other_issue(), body='outro pedido')], selected_config=config)
    model = ScriptedModel(
        responses=[
            AIMessage(
                content='', tool_calls=[{'name': 'recall', 'args': {'id': 'conversation:7'}, 'id': 'read-origin'}]
            ),
            output(),
        ]
    )
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
    assert route(config, database)['conversations_decided']['start_task'] == 1
    recalled = [json.loads(message.content) for message in model.received[-1] if isinstance(message, ToolMessage)]
    assert recalled[0]['events'][0]['text'] == other_request
    dispatch(config, database)
    task_id = rows(database, 'tasks')[-1]['id']
    db = store.connect(database)
    try:
        context = conversation_context(db, other_issue()['url'], config)
    finally:
        db.close()
    assert context['objects'].get('conversation:7')['events'][0]['text'] == other_request
    assert [task['request'] for task in context['open_tasks']] == [other_request, 'outro pedido']
    spawn = fake_bb.calls(['thread', 'spawn'])[-1]['stdin']
    assert 'outro pedido' in spawn and other_request not in spawn
    assert '"objects"' not in spawn
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resposta da segunda tarefa')
    fake_bb.configure(logs={'thr_test_2': fake_bb.state()['logs']['thr_test_1']})
    dispatch(config, database)
    summaries = []
    memory_route(
        config,
        database,
        summarize=lambda _, summary_context: summaries.append(summary_context) or {'summary': 'Resumo'},
    )
    assert len(summaries) == 1
    assert 'outro pedido' in summaries[0]['conversation_request']
    assert summaries[0]['worker_final_response'] == 'Resposta da segunda tarefa'
    assert other_request not in json.dumps(summaries)
    assert 'open_tasks' not in summaries[0] and 'objects' not in summaries[0]
    close(database, task_id, reason='issue_closed')
    memories = []
    memory_route(config, database, remember=lambda _, memory_context: memories.append(memory_context) or [])
    assert len(memories) == 1 and memories[0]['task_id'] == task_id
    assert 'outro pedido' in json.dumps(memories)
    assert other_request not in json.dumps(memories)
    assert 'open_tasks' not in memories[0] and 'objects' not in memories[0]


def test_priority_cycle_and_daily_budget(router_worker, database, run_cycle, fake_bb):
    close(database)
    add_task(router_worker, database, run_cycle)
    turns(fake_bb, 'Resposta')
    fake_bb.configure(logs={'thr_test_2': fake_bb.state()['logs']['thr_test_1']})
    dispatch(router_worker, database)
    run_cycle([other_issue(9)], selected_config=router_worker)
    config = replace(router_worker, router=replace(router_worker.router, cycle_event_limit=2, daily_event_limit=3))
    result = memory_route(
        config, database, lambda *_: pytest.fail('Memória sem orçamento'), summarize=lambda *_: {'summary': 'Resumo'}
    )
    assert result['conversations_decided']['ignore'] == result['summaries_written'] == 1
    assert result['limit_reached'] == 'cycle' and rows(database, 'memory_calls') == []
    assert memory_route(config, database, lambda *_: ['Nota'])['notes_written'] == 1
    db = store.connect(database)
    assert daily_calls(db, 'owner/project', CYCLE.date().isoformat()) == 3
    db.close()
    close(database)
    result = memory_route(config, database, lambda *_: pytest.fail('Limite diário'))
    assert result['limit_reached'] == 'daily'
    result = route(
        config,
        database,
        decide=lambda *_: decision('ignore'),
        remember=lambda *_: [],
        clock=lambda: CYCLE + timedelta(days=1),
    )
    assert result['limit_reached'] is None and len(rows(database, 'memory_calls')) == 2


def test_execution_three_attempts_and_other_task(router_worker, database, run_cycle):
    first = rows(database, 'tasks')[0]['id']
    second = add_task(router_worker, database, run_cycle)
    close(database)
    calls = []

    def remember(_, context):
        calls.append(context['task_id'])
        if context['task_id'] == first:
            raise TimeoutError('mensagem interna')
        return ['Nota da outra tarefa']

    for i in range(4):
        result = memory_route(router_worker, database, remember)
        assert len(result['memory_failed']) == int(i < 3)
    assert calls == [first, second, first, first]
    assert [call['state'] for call in rows(database, 'memory_calls')] == ['error', 'done', 'error', 'failed']
    assert rows(database, 'memory_calls')[-1]['error'] == 'Falha na execução da memória: TimeoutError.'
    assert list_notes(database)[0]['task_id'] == second


@pytest.mark.parametrize('value,cause', [({}, 'esperada uma lista de textos'), (['boa', 42], 'nota não textual')])
def test_invalid_processed_without_notes(router_worker, database, value, cause):
    close(database)
    memory_route(router_worker, database, lambda *_: value)
    memory_route(router_worker, database, lambda *_: pytest.fail('Saída inválida não repete'))
    (call,) = rows(database, 'memory_calls')
    assert call['state'] == 'done' and cause in call['error'] and list_notes(database) == []


def test_notes_readonly_and_forget_cli(router_worker, database, router_file, capsys):
    close(database)
    memory_route(router_worker, database, lambda *_: ['Nota humana'])
    calls = rows(database, 'memory_calls')
    before = database.read_bytes(), database.stat().st_mtime_ns
    assert cli.main(['notes', '--database', str(database)]) == 0
    (note,) = json.loads(capsys.readouterr().out)
    assert before == (database.read_bytes(), database.stat().st_mtime_ns)
    args = ['forget', note['id'], '--config', str(router_file), '--database', str(database), '--requester']
    assert cli.main(args + ['mallory']) == 1
    assert len(list_notes(database)) == 1 and rows(database, 'note_deletions') == []
    assert cli.main(args + ['ALICE']) == 0
    assert list_notes(database) == []
    (deletion,) = rows(database, 'note_deletions')
    assert deletion['note_id'] == note['id'] and deletion['requester'] == 'ALICE' and deletion['deleted_at']
    assert deletion['text'] == 'Nota humana' and deletion['task_id'] == note['task_id']
    assert cli.main(args + ['alice']) == 1
    assert len(rows(database, 'note_deletions')) == 1
    assert rows(database, 'memory_calls') == calls
    assert memory_route(router_worker, database)['notes_evicted'] == 0


def test_memory_agent_three_sync_calls(monkeypatch):
    model = ScriptedModel(responses=[output({'new_notes': ['Nota']}) for _ in range(3)])
    construction = []
    monkeypatch.setattr(
        router_agent, 'init_chat_model', lambda name, **kwargs: construction.append((name, kwargs)) or model
    )

    def forbidden(*args, **kwargs):
        pytest.fail('Memória exige invoke síncrono')

    monkeypatch.setattr(asyncio, 'run', forbidden)
    monkeypatch.setattr(asyncio, 'new_event_loop', forbidden)
    monkeypatch.setattr(asyncio.BaseEventLoop, 'run_until_complete', forbidden)
    monkeypatch.setattr(ScriptedModel, 'ainvoke', forbidden)
    context = {'closed_reason': 'closed', 'events': [], 'existing_notes': []}
    assert [router_agent.remember(MODEL, context).value for _ in range(3)] == [['Nota']] * 3
    assert construction == [(MODEL, {'max_retries': 0, 'timeout': 120})] * 3 and model.responses == []
    assert [[tool['name'] for tool in tools] for tools in model.offered] == [['read_file']] * 3
    for binding in model.bindings:
        schema = binding['response_format']['json_schema']['schema']
        assert schema['title'] == 'RepositoryMemory'
        assert schema['properties'] == {'new_notes': {'type': 'array', 'items': {'type': 'string'}}}
        assert schema['required'] == ['new_notes'] and schema['additionalProperties'] is False
    system = model.received[0][0].content
    assert 'Sua saída é somente o que falta na memória: o campo new_notes.' in system
    assert 'mesmo com outras palavras ou com menos detalhe, NÃO devolva essa nota.' in system
    assert 'Na maioria das tarefas a resposta certa é new_notes vazio.' in system
    assert 'não cite números de issue, de PR nem identificadores de tarefa' in system
    assert 'Uma tarefa fechada sem merge não prova que o pedido foi recusado.' in system
    assert 'Devolva no máximo duas notas novas' in system
    assert json.loads(model.received[0][1].content) == context


@pytest.mark.parametrize('policy', ['explicit', 'candidate', 'ignore'])
def test_other_policy_no_call_import_or_notes(router_worker, database, monkeypatch, policy):
    close(database)
    original = builtins.__import__

    def importing(name, *args, **kwargs):
        if name in ('router_model', 'deepagents', 'langchain', 'langchain_anthropic'):
            pytest.fail('SDK importado')
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', importing)
    result = route(
        replace(router_worker, policy=policy, router=None), database, remember=lambda *_: pytest.fail('Modelo chamado')
    )
    assert result == {'status': 'disabled'}
    assert rows(database, 'memory_calls') == list_notes(database) == []


@pytest.mark.parametrize('case', ['accepted', 'discarded', 'execution', 'invalid'])
def test_secret_not_in_audit_output_logs_or_database(router_worker, database, monkeypatch, capsys, caplog, case):
    secret = 'anthropic-private-value'
    monkeypatch.setenv('ANTHROPIC_API_KEY', secret)
    close(database)

    def remember(*_):
        if case == 'execution':
            raise RuntimeError(secret)
        if case == 'invalid':
            raise InvalidMemoryOutput('Inválida: ' + secret)
        return [secret] if case == 'accepted' else ['A', 'B', secret]

    print(json.dumps(memory_route(router_worker, database, remember)))
    print(json.dumps(list_notes(database)))
    output = capsys.readouterr()
    with sqlite3.connect(database) as db:
        dump = '\n'.join(db.iterdump())
    assert secret not in output.out + output.err + caplog.text + dump
    assert secret.encode() not in database.read_bytes()


@pytest.mark.parametrize('database', ['before_reactions'], indirect=True)
def test_v13_migration_preserves_data_and_oldest_closed_first(router_worker, database, run_cycle, fake_bb):
    turns(fake_bb, 'Resposta real simulada')
    dispatch(router_worker, database)
    memory_route(router_worker, database, summarize=lambda *_: {'summary': 'Resumo publicado'})
    dispatch(router_worker, database)
    first = rows(database, 'tasks')[0]['id']
    second = add_task(router_worker, database, run_cycle)
    run_cycle([other_issue(9)], selected_config=router_worker)
    memory_route(router_worker, database)
    close(database, first, when='2026-01-02T10:00:00+00:00')
    close(database, second, reason='closed', when='2026-01-01T10:00:00+00:00')
    with sqlite3.connect(database) as db:
        for table in ('router_decisions', 'worker_summaries'):
            db.execute(f'ALTER TABLE {table} DROP COLUMN input_tokens')
            db.execute(f'ALTER TABLE {table} DROP COLUMN output_tokens')
        db.execute('ALTER TABLE router_decisions DROP COLUMN publication_required')
        for table in ('router_requeues', 'note_deletions', 'repository_notes', 'memory_calls'):
            db.execute(f'DROP TABLE {table}')
        restore_v16_plans(db)
        db.execute("DROP TABLE router_failures")
        db.execute('DROP TABLE webhook_deliveries')
        db.execute('ALTER TABLE tasks DROP COLUMN pr_read_pending')
        db.execute('ALTER TABLE tasks DROP COLUMN memory')
        db.execute('ALTER TABLE router_decisions DROP COLUMN memory')
        db.execute('DROP TABLE task_records')
        db.execute('DROP TABLE subject_versions')
        db.execute('DROP TABLE read_threads')
        db.execute('ALTER TABLE tasks DROP COLUMN thread_archived_at')
        db.execute('DROP TABLE sessions')
        db.execute('DROP TABLE page_comments')
        db.execute('DROP TABLE task_follows')
        db.execute('DROP TABLE task_visits')
        db.execute('DROP TABLE conversation_links')
        db.execute('DROP TABLE conversation_messages')
        db.execute('DROP TABLE linear_cards')
        db.execute('DROP TABLE memory_requests')
        drop_worker_columns(db)
        db.execute('PRAGMA user_version = 12')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {
            table: ', '.join(['rowid', *(column_info[1] for column_info in db.execute(f'PRAGMA table_info({table})'))])
            for table in tables
        }
        before = {table: db.execute(f'SELECT {columns[table]} FROM {table}').fetchall() for table in tables}
    assert before['worker_summaries'] and before['router_decisions'] and before['effect_triggers']
    db = store.connect(database)
    assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
    assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    for table in tables:
        assert [tuple(row) for row in db.execute(f'SELECT {columns[table]} FROM {table}')] == before[table]
    db.close()
    calls = []
    config = replace(router_worker, router=replace(router_worker.router, cycle_event_limit=1))
    for _ in range(3):
        memory_route(config, database, lambda _, memory_context: calls.append(memory_context['task_id']) or [])
    assert calls == [second, first]


def test_memory_context_includes_decisions_current_notes_and_only_published_summaries(
    router_worker, database, run_cycle, fake_bb
):
    close(database)
    memory_route(router_worker, database, lambda *_: ['Nota anterior'])
    run_cycle([other_issue()], selected_config=router_worker)
    route(router_worker, database, decide=lambda *_: decision())
    dispatch(router_worker, database)
    turns(fake_bb, 'Resposta ainda não publicada')
    fake_bb.configure(logs={'thr_test_2': fake_bb.state()['logs']['thr_test_1']})
    dispatch(router_worker, database)
    memory_route(router_worker, database, summarize=lambda *_: {'summary': 'Resumo não publicado'})
    assert rows(database, 'worker_summaries')[0]['summary'] == 'Resumo não publicado'
    close(database)
    contexts = []
    memory_route(router_worker, database, lambda _, memory_context: contexts.append(memory_context) or [])
    (context,) = contexts
    assert context['decisions'] == [decision()]
    assert context['existing_notes'] == ['Nota anterior']
    assert 'notes' not in context
    assert context['summaries'] == []


@pytest.mark.parametrize(
    'content,cause',
    [
        ('null', 'Agente de memória terminou sem resposta estruturada.'),
        ('{"new_notes": [42]}', 'Lista de memória contém nota não textual.'),
        ('JSON inválido', 'Saída estruturada da memória recusada pelo SDK: Failed to parse structured output'),
    ],
)
def test_memory_sdk_invalid_output_is_processed(router_worker, database, monkeypatch, content, cause):
    close(database)
    model = ScriptedModel(responses=[AIMessage(content=content)])
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
    result = route(router_worker, database)
    assert not route(router_worker, database)['memory_failed']
    (call,) = rows(database, 'memory_calls')
    assert result['memory_failed'][0]['error'] == call['error']
    assert call['state'] == 'done' and call['error'].startswith(cause) and list_notes(database) == []
    assert len(model.offered) == 1


def test_interrupted_calls_count_toward_three_attempts(router_worker, database):
    from fake_github import Crash

    close(database)

    def crash(*_):
        raise Crash()

    for _ in range(3):
        with pytest.raises(Crash):
            memory_route(router_worker, database, crash)
    memory_route(router_worker, database, lambda *_: pytest.fail('Quarta tentativa'))
    calls = rows(database, 'memory_calls')
    assert [call['state'] for call in calls] == ['error', 'error', 'failed']
    assert all('interrompida' in call['error'] for call in calls)


def test_notes_missing_database_does_not_create_file(tmp_path):
    database = tmp_path / 'missing.sqlite3'
    with pytest.raises(sqlite3.OperationalError):
        list_notes(database)
    assert not database.exists()


def test_forget_rejects_other_repository(router_worker, database):
    close(database)
    memory_route(router_worker, database, lambda *_: ['Nota'])
    (note,) = list_notes(database)
    with pytest.raises(SuperagentError, match='inexistente'):
        forget(replace(router_worker, repository='other/repo'), database, note['id'], 'alice')
    assert list_notes(database) == [note] and rows(database, 'note_deletions') == []


def test_memory_event_text_is_cut_before_call(router_worker, database, run_cycle):
    run_cycle(comments=[comment(id=900, body='b' * 12000)], selected_config=router_worker)
    run_cycle([issue(title='t' * 9000, body='@robot ' + 'c' * 12000)], selected_config=router_worker)
    close(database)
    contexts = []
    memory_route(router_worker, database, lambda _, context: contexts.append(context) or [])
    (context,) = contexts
    large_comment = next(event for event in context['events'] if event['external_id'] == 900)
    large_issue = next(event for event in context['events'] if event['title'].startswith('tt'))
    marker = '[texto cortado pelo limite do router]'
    assert len(large_comment['body']) == 8000 and large_comment['body'].endswith(marker)
    assert len(large_issue['title']) == len(large_issue['body']) == 4000
    assert large_issue['title'].endswith(marker) and large_issue['body'].endswith(marker)
    assert context['omitted_events'] == 0
    originals = rows(database, 'triggers')
    assert next(event for event in originals if event['external_id'] == 900)['body'] == 'b' * 12000
    assert any(event['title'] == 't' * 9000 for event in originals)


@pytest.mark.parametrize('reason', ['merged', 'closed'])
def test_memory_total_context_keeps_recent_events_summaries_and_reason(
    router_worker, database, fake_bb, run_cycle, reason
):
    turns(fake_bb, 'Resultado do primeiro turno')
    dispatch(router_worker, database)
    memory_route(router_worker, database, summarize=lambda *_: {'summary': 'Primeiro resumo publicado'})
    dispatch(router_worker, database)
    turns(fake_bb, 'Resultado do primeiro turno', 'Resultado do segundo turno')
    dispatch(router_worker, database)
    memory_route(router_worker, database, summarize=lambda *_: {'summary': 'Segundo resumo publicado'})
    dispatch(router_worker, database)
    comments = [
        comment(id=900 + i, body=f'evento-{i}:' + '\\"\n' * 2000, created_at=f'2026-01-01T14:{i:02d}:00Z')
        for i in range(40)
    ]
    run_cycle(comments=list(reversed(comments)), selected_config=router_worker)
    close(database, reason=reason)
    contexts = []
    memory_route(router_worker, database, lambda _, context: contexts.append(context) or [])
    (context,) = contexts
    assert len(json.dumps(context, ensure_ascii=False)) <= 128000
    assert context['omitted_events'] > 0
    assert len(context['events']) + context['omitted_events'] == 41
    expected_ids = [123, *range(900, 940)]
    assert [event['external_id'] for event in context['events']] == expected_ids[context['omitted_events'] :]
    assert context['summaries'] == [
        {'turn_seq': 4, 'summary': 'Primeiro resumo publicado'},
        {'turn_seq': 8, 'summary': 'Segundo resumo publicado'},
    ]
    assert context['closed_reason'] == reason
    assert len(rows(database, 'triggers')) == 41


def test_memory_preserved_summaries_over_budget_never_call_model(router_worker, database, fake_bb):
    fake_bb.configure(commit_count=0)
    text = '\\"\n' * 666 + '.'
    for index in range(34):
        turns(fake_bb, *['Resultado'] * (index + 1))
        dispatch(router_worker, database)
        memory_route(router_worker, database, summarize=lambda *_: {'summary': text})
        dispatch(router_worker, database)
    saved = rows(database, 'worker_summaries')
    assert len(saved) == 34 and all(item['summary'] == text for item in saved)
    close(database)
    result = memory_route(router_worker, database, lambda *_: pytest.fail('Contexto acima do limite chamou modelo'))
    assert result['memory_failed'][0]['error'] == 'Falha na execução da memória: MemoryContextTooLarge.'
    (call,) = rows(database, 'memory_calls')
    assert call['state'] == 'error' and call['error'] == result['memory_failed'][0]['error']
    assert rows(database, 'worker_summaries') == saved
