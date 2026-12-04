import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta

import httpx
import pytest
from conftest import BASELINE, comment, rows
from helpers import CYCLE, TOKEN, issue

from superagent import cli
from superagent.adapters._github_publication import PublicationAPI
from superagent.common._config import Config, SuperagentError
from superagent.common._store import connect, list_tasks
from superagent.dispatch._tasks import create_tasks
from superagent.intake._ingest import ingest


@pytest.mark.parametrize(
    ('command', 'failures', 'partial'),
    [
        ('ingest', 'deliveries_failed', False),
        ('ingest', 'deliveries_failed', True),
        ('route', 'conversations_failed', False),
        ('sync', 'tasks_failed', False),
        ('dispatch', 'tasks_failed', False),
    ],
)
def test_step_command_redacts_failures(command, failures, partial, config_file, database, monkeypatch, capsys):
    secret = 'fake-step-output-token'
    monkeypatch.setenv('TEST_OUTPUT_TOKEN', secret)

    def step(*args):
        result = {failures: [{'error': f'Falha: {secret}'}]}
        if partial:
            error = SuperagentError(f'Falha do passo: {secret}')
            error.ingest_result = result
            raise error
        return result

    monkeypatch.setattr(cli, command, step)
    args = [command, '--database', str(database)]
    if command != 'sync':
        args.extend(['--config', str(config_file)])
    assert cli.main(args) == 1
    output = capsys.readouterr()
    assert json.loads(output.out) == {failures: [{'error': 'Falha: [credencial omitida]'}]}
    assert output.err == ('Falha do passo: [credencial omitida]\n' if partial else '')


def test_changes_add_records_history_for_selected_repositories_once(config_file, database, capsys):
    config_file.write_text(config_file.read_text() + '\n[repositories."acme/outro"]\nproject = "proj_other"\n')
    original = config_file.read_bytes()
    command = [
        'changes',
        'add',
        '--config',
        str(config_file),
        '--database',
        str(database),
        '--before',
        'null',
        '--after',
        '60',
    ]
    key = ['--key', 'watchdog.pr_stale_minutes']
    moment_option = ['--at', '2026-01-01T21:00:00-03:00']
    assert cli.main([*command, *key, *moment_option, '--repository', 'ACME/OUTRO']) == 0
    (selected,) = json.loads(capsys.readouterr().out)
    assert selected['repository'] == 'acme/outro'
    assert selected['type'] == 'config' and selected['target'] == 'watchdog.pr_stale_minutes'
    assert selected['applied_at'] == CYCLE.isoformat()
    assert selected['config_values'] == {'before': None, 'after': 60}

    assert cli.main([*command, *key, *moment_option]) == 0
    (remaining,) = json.loads(capsys.readouterr().out)
    assert remaining == selected | {'id': remaining['id'], 'repository': 'owner/project'}
    assert cli.main([*command, *key, *moment_option]) == 0
    assert json.loads(capsys.readouterr().out) == []

    with pytest.raises(SystemExit) as error:
        cli.main([*command, '--key', 'github.policy', *moment_option])
    assert error.value.code == 2
    assert 'github.policy' in capsys.readouterr().err
    assert cli.main([*command, *key, '--at', '9999-01-01T00:00:00Z']) == 1
    assert 'não pode estar no futuro' in capsys.readouterr().err

    assert [row['id'] for row in rows(database, 'changes')] == [selected['id'], remaining['id']]
    assert config_file.read_bytes() == original


@pytest.mark.parametrize("commit, expected", [("abc123", "abc123"), (None, None), ("", None)])
def test_cli_version(commit, expected, monkeypatch, capsys, tmp_path):
    if commit is None:
        monkeypatch.delenv("SUPERAGENT_COMMIT", raising=False)
    else:
        monkeypatch.setenv("SUPERAGENT_COMMIT", commit)

    def forbidden(*args, **kwargs):
        pytest.fail("version tentou carregar configuração, abrir banco ou acessar a rede")

    monkeypatch.setattr(Config, "load", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)
    directory = tmp_path / "empty"
    directory.mkdir()
    monkeypatch.chdir(directory)

    assert cli.main(["version"]) == 0
    output = capsys.readouterr()
    assert not output.err
    assert len(output.out.splitlines()) == 1
    assert json.loads(output.out) == {"commit": expected}
    assert not list(directory.iterdir())


def test_config_and_entrypoint(config_file, config, tmp_path):
    assert Config.load(config_file) == config
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "superagent.cli",
            "ingest",
            "--config",
            str(config_file),
            "--database",
            str(tmp_path / "new.sqlite3"),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout)["status"] == "initialized"
    assert TOKEN not in result.stdout + result.stderr


class StatusClock:
    @staticmethod
    def now(tzinfo):
        return CYCLE


def test_status_text_and_json(router_file, database, worker, page_history, monkeypatch, capsys, fake_bb, fake_github):
    closed_task = page_history()
    router_file.write_text(
        router_file.read_text().replace('[bb]', '[bb]\nreasoning_level = "high"')
        + '''
[repositories."acme/other"]
project = "other"
[review]
provider = "codex"
model = "review-model"
[notes]
provider = "codex"
model = "notes-model"
every_merged_tasks = 2
'''
    )
    monkeypatch.setenv('SUPERAGENT_COMMIT', 'abc123')
    monkeypatch.setattr(cli, 'datetime', StatusClock)
    now = CYCLE.isoformat()
    with connect(database) as db:
        db.execute(
            "INSERT INTO loop_heartbeats (repository, step, finished_at, failures) VALUES ('owner/project', 'dispatch', ?, 4)",
            (now,),
        )
        for eid, kind, state, effect_state in [
            ('r1', 'review', 'running', 'inflight'),
            ('r2', 'review', 'pending', 'uncertain'),
            ('r3', 'review', 'completed', 'accepted'),
            ('closed-pr', 'review', 'running', 'accepted'),
            ('closed-task', 'review', 'running', 'accepted'),
            ('n1', 'notes', 'pending', 'pending'),
            ('n2', 'notes', 'failed', 'accepted'),
        ]:
            db.execute(
                """INSERT INTO effects (id, kind, state, machine, created_at, updated_at)
                          VALUES (?, 'read_spawn', ?, 'machine', ?, ?)""",
                (eid, effect_state, now, now),
            )
            db.execute(
                """INSERT INTO read_threads (effect_id, type, state, repository, requester, pr_number, request_data)
                          VALUES (?, ?, ?, 'owner/project', 'alice', ?, '{}')""",
                (eid, kind, state, 12 if kind == 'review' else None),
            )
        db.execute("UPDATE read_threads SET pr_closed_at = ? WHERE effect_id = 'closed-pr'", (now,))
        db.execute(
            "UPDATE read_threads SET task_id = ?, commit_sha = 'abc' WHERE effect_id = 'closed-task'", (closed_task,)
        )
        for mid, date in [('today', now), ('yesterday', (CYCLE - timedelta(days=1)).isoformat())]:
            db.execute(
                """INSERT INTO conversation_messages
                          (id, login, speaker, text, created_at, state, attempted_at, budget_repository)
                          VALUES (?, 'alice', 'person', 'teste', ?, 'failed', ?, 'owner/project')""",
                (mid, date, date),
            )
    before = database.read_bytes(), database.stat().st_mtime_ns
    calls = fake_bb.calls(), list(fake_github.calls)
    args = ['status', '--config', str(router_file), '--database', str(database)]
    assert cli.main([*args, '--json']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['commit'] == 'abc123'
    assert report['models'] == {
        'worker': 'claude-haiku-5-5',
        'reasoning_level': 'high',
        'service_tier': None,
        'router': 'anthropic:claude-haiku-5-5',
        'review': 'review-model',
        'notes': 'notes-model',
    }
    assert report['counts'] == {
        'open_tasks': 1,
        'pending_effects': 2,
        'uncertain_effects': 2,
        'active_reviews': 2,
        'active_notes': 1,
        'active_portraits': 0,
        'active_investigations': 0,
    }
    empty_steps = dict.fromkeys(('ingest', 'route', 'sync', 'dispatch'))
    assert report['repositories'] == {
        'owner/project': {
            'steps': empty_steps | {'dispatch': {'finished_at': now, 'failures': 4}},
            'router_usage': {'used': 1, 'daily_event_limit': 100},
        },
        'acme/other': {'steps': empty_steps, 'router_usage': {'used': 0, 'daily_event_limit': 100}},
    }
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    header, repositories = output.split('owner/project')
    for line in (
        'Commit: abc123',
        'Worker: claude-haiku-5-5 (esforço: high)',
        'Router: anthropic:claude-haiku-5-5',
        'Revisor: review-model',
        'Notas: notes-model',
        'Tarefas abertas: 1',
        'Efeitos pendentes: 2',
        'Efeitos incertos: 2',
        'Revisões em andamento: 2',
        'Rodadas de notas em andamento: 1',
        'Rodadas de retrato em andamento: 0',
    ):
        assert line in header.splitlines()
    principal, other = repositories.split('acme/other')
    for section in (principal, other):
        for step in ('ingest', 'route', 'sync'):
            assert f'{step}: sem batida' in section
    assert f'dispatch: {now} (falhas: 4)' in principal and 'Uso do router hoje (UTC): 1/100' in principal
    assert 'dispatch: sem batida' in other and 'Uso do router hoje (UTC): 0/100' in other
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before
    assert (fake_bb.calls(), fake_github.calls) == calls


def test_status_shows_worker_service_tier(config_file, database, capsys):
    config_file.write_text(config_file.read_text().replace('[bb]', '[bb]\nservice_tier = "fast"'))
    options = ['status', '--config', str(config_file), '--database', str(database)]

    assert cli.main([*options, '--json']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['models']['service_tier'] == 'fast'

    assert cli.main(options) == 0
    assert 'Worker: claude-haiku-5-5 (esforço: padrão, modo: fast)' in capsys.readouterr().out.splitlines()


def test_status_interval(config_file, database, monkeypatch, capsys):
    monkeypatch.setattr(cli, 'datetime', StatusClock)
    with connect(database) as db:
        db.executemany(
            'INSERT INTO loop_heartbeats (repository, step, finished_at, failures) VALUES (\'owner/project\', ?, ?, 0)',
            [(step, (CYCLE - timedelta(seconds=age)).isoformat()) for step, age in [('ingest', 181), ('sync', 180)]],
        )
    args = ['status', '--config', str(config_file), '--database', str(database), '--interval', '60']
    assert cli.main([*args, '--json']) == 0
    steps = json.loads(capsys.readouterr().out)['repositories']['owner/project']['steps']
    assert steps['ingest']['stale'] is True and steps['sync']['stale'] is False
    assert 'route' not in steps and steps['dispatch'] is None
    assert cli.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.strip().split(':')[0] for line in lines if 'atrasado' in line] == ['ingest']


def test_status_paths_from_environment(config_file, database, monkeypatch, capsys, tmp_path):
    args = ["status", "--json"]
    monkeypatch.setenv("SUPERAGENT_CONFIG", str(config_file))
    monkeypatch.setenv("SUPERAGENT_DATABASE", str(database))
    assert cli.main(args) == 0
    assert "owner/project" in json.loads(capsys.readouterr().out)["repositories"]

    monkeypatch.setenv("SUPERAGENT_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("SUPERAGENT_DATABASE", str(tmp_path / "missing.sqlite3"))
    assert cli.main([*args, "--config", str(config_file), "--database", str(database)]) == 0
    assert "owner/project" in json.loads(capsys.readouterr().out)["repositories"]

    monkeypatch.delenv("SUPERAGENT_CONFIG")
    monkeypatch.delenv("SUPERAGENT_DATABASE")
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == 2
    assert "the following arguments are required: --config, --database" in capsys.readouterr().err


@pytest.mark.parametrize(
    "content",
    [
        "not toml",
        'repository = "oops"',
        'repository = "owner/project"\nagent_login = "robot"\nallowed_authors = "alice"\n[github]\npolicy = "explicit"',
        'repository = "owner/project"\nagent_login = "robot"\nallowed_authors = []\n[github]\npolicy = "unsupported"',
    ],
)
def test_invalid_config_is_not_echoed(config_file, content):
    config_file.write_text(content + f'\n# {TOKEN}\n')
    with pytest.raises(SuperagentError) as error:
        Config.load(config_file)
    assert TOKEN not in str(error.value)


def test_token_configuration_is_rejected(config_file):
    config_file.write_text(config_file.read_text() + f'token = "{TOKEN}"\n')
    with pytest.raises(SuperagentError):
        Config.load(config_file)


def test_cli_lists_json_and_filters(database, run_cycle, capsys):
    run_cycle([issue(), issue(id=2, user={"login": "robot"})])
    assert cli.main(["triggers", "--database", str(database)]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 2
    for decision in ("candidate", "ignored"):
        assert cli.main(["triggers", "--database", str(database), "--decision", decision]) == 0
        (trigger,) = json.loads(capsys.readouterr().out)
        assert trigger["decision"] == decision


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_cli_api_errors_do_not_disclose_token(config_file, database, monkeypatch, capsys, status):
    def run(config, path):
        return ingest(
            config,
            path,
            clock=lambda: CYCLE,
            transport=httpx.MockTransport(lambda request: httpx.Response(status, text=TOKEN)),
        )

    monkeypatch.setattr(cli, "ingest", run)
    assert cli.main(["ingest", "--config", str(config_file), "--database", str(database)]) == 1
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert f"HTTP {status}" in captured.err


@pytest.mark.parametrize("command", ["triggers", "tasks", "tasks --format text", "deliveries"])
def test_cli_database_errors_do_not_disclose_token_or_create_file(tmp_path, capsys, command):
    path = tmp_path / TOKEN
    assert cli.main([*command.split(), "--database", str(path)]) == 1
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err
    assert not path.exists()


def test_cli_tasks_text_groups_read_only(database, config, run_cycle, monkeypatch, capsys, fake_bb, fake_github):
    issues = [
        issue(
            id=number,
            number=number,
            url=f'https://api.github.com/repos/owner/project/issues/{number}',
            title=f'Pedido {number}',
        )
        for number in (7, 8, 9)
    ]
    run_cycle(issues)
    db = connect(database)
    try:
        create_tasks(db, config, PublicationAPI(db, config), failures=[])
    finally:
        db.close()
    active, stopped, closed = rows(database, 'tasks')
    run_cycle([issues[0] | {'title': 'Título atualizado'}], [comment()])
    with sqlite3.connect(database) as db:
        db.execute("UPDATE tasks SET created_at = '2026-01-01T21:45:00+00:00'")
        db.execute(
            "UPDATE tasks SET closed_at = ?, closed_reason = 'closed' WHERE id = ?", (CYCLE.isoformat(), closed['id'])
        )
        for task, reason, since, resolved in (
            (active, 'stale_pr', '2026-01-01T23:00:00+00:00', None),
            (active, 'pending_command', '2026-01-01T20:00:00+00:00', CYCLE.isoformat()),
            (stopped, 'pending_plan', '2026-01-01T23:15:00+00:00', None),
            (stopped, 'thread_error', '2026-01-01T21:45:00+00:00', None),
            (closed, 'thread_error', '2026-01-01T21:45:00+00:00', None),
        ):
            db.execute(
                'INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, closed_at, details) VALUES (?, ?, ?, ?, ?)',
                (task['id'], reason, since, resolved, '{}'),
            )
    expected_json = list_tasks(database)
    assert all('number' not in task and 'title' not in task for task in expected_json)
    before = database.read_bytes(), database.stat().st_mtime_ns
    bb_calls, gh_calls = fake_bb.calls(), list(fake_github.calls)

    class Clock(datetime):
        @classmethod
        def now(cls, tzinfo=None):
            return CYCLE

    def forbidden(*args, **kwargs):
        pytest.fail('tasks tentou carregar configuração ou acessar a rede')

    original_connect = sqlite3.connect

    def read_only(path, **kwargs):
        assert path.endswith('?mode=ro') and kwargs == {'uri': True}
        db = original_connect(path, **kwargs)
        db.set_authorizer(
            lambda action, *args: (
                sqlite3.SQLITE_OK if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ) else sqlite3.SQLITE_DENY
            )
        )
        return db

    monkeypatch.setattr(cli, 'datetime', Clock)
    monkeypatch.setattr(Config, 'load', forbidden)
    monkeypatch.setattr(httpx.Client, 'send', forbidden)
    monkeypatch.setattr(sqlite3, 'connect', read_only)
    monkeypatch.delenv('SUPERAGENT_GITHUB_TOKEN')
    assert cli.main(['tasks', '--database', str(database), '--format', 'text']) == 0
    output = capsys.readouterr()
    assert output.err == ''
    assert output.out == (
        'Em andamento\n'
        'owner/project #7 — Título atualizado — aberta há 2h 15min; sem parada registrada; PR sem atividade há 1h 0min\n'
        '  https://github.com/owner/project/issues/7\n\n'
        'Paradas ou aguardando\n'
        'owner/project #8 — Pedido 8 — plano aguardando aprovação há 45min; thread em erro há 2h 15min\n'
        '  https://github.com/owner/project/issues/8\n'
    )
    for options in ([], ['--format', 'json']):
        assert cli.main(['tasks', '--database', str(database), *options]) == 0
        assert json.loads(capsys.readouterr().out) == expected_json
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before
    assert fake_bb.calls() == bb_calls and fake_github.calls == gh_calls


@pytest.mark.parametrize(
    'reason, label',
    [
        ('thread_error', 'thread em erro'),
        ('pending_command', 'comando aguardando aprovação'),
        ('uncertain_effect', 'efeito incerto'),
        ('pending_plan', 'plano aguardando aprovação'),
        ('awaiting_reply', 'worker aguardando resposta'),
        ('pr_head_diverged', 'cabeça do PR divergente'),
        ('long_turn', 'turno longo'),
    ],
)
def test_tasks_text_stops_for_each_reason(reason, label):
    task = {
        'id': 'task-1',
        'number': 7,
        'repository': 'owner/project',
        'title': 'Pedido',
        'closed_at': None,
        'created_at': CYCLE.isoformat(),
        'conversation_url': 'https://api.github.com/repos/owner/project/issues/7',
        'stalled_reasons': [{'reason': reason, 'first_seen_at': '2026-01-01T23:15:00+00:00'}],
    }
    assert cli.format_tasks([task], CYCLE) == (
        'Em andamento\nNenhuma tarefa.\n\nParadas ou aguardando\n'
        f'owner/project #7 — Pedido — {label} há 45min\n  https://github.com/owner/project/issues/7'
    )
    task['stalled_reasons'] = []
    assert cli.format_tasks([task], CYCLE) == (
        'Em andamento\nowner/project #7 — Pedido — aberta há 0min; sem parada registrada\n'
        '  https://github.com/owner/project/issues/7\n\nParadas ou aguardando\nNenhuma tarefa.'
    )


@pytest.mark.parametrize(
    'since, elapsed',
    [
        ('2026-01-01T23:59:01+00:00', '0min'),
        ('2026-01-01T23:59:00+00:00', '1min'),
        ('2026-01-01T23:00:00+00:00', '1h 0min'),
        ('2026-01-01T00:00:00+00:00', '1d 0min'),
        ('2025-12-31T21:45:00+00:00', '1d 2h 15min'),
        ('2025-12-31T18:45:00-03:00', '1d 2h 15min'),
    ],
)
def test_tasks_text_elapsed(since, elapsed):
    task = {
        'id': 'task-1',
        'number': 7,
        'repository': 'owner/project',
        'title': 'Pedido',
        'closed_at': None,
        'created_at': since,
        'conversation_url': 'https://github.com/owner/project/issues/7',
        'stalled_reasons': [],
    }
    assert f'owner/project #7 — Pedido — aberta há {elapsed}; sem parada registrada' in cli.format_tasks([task], CYCLE)


@pytest.mark.parametrize('title', ['Título da issue\ncom quebra', None])
def test_cli_tasks_text_issue_title_for_comment_task(title, database, config, run_cycle, capsys):
    run_cycle([issue(title=title, body='Sem menção ao agente')] if title is not None else [], [comment()])
    db = connect(database)
    try:
        create_tasks(db, config, PublicationAPI(db, config), failures=[])
    finally:
        db.close()
    (task,) = rows(database, 'tasks')
    origin = next(trigger for trigger in rows(database, 'triggers') if trigger['identity'] == task['trigger_id'])
    assert origin['kind'] == 'comment' and origin['title'] == ''
    assert cli.main(['tasks', '--database', str(database), '--format', 'text']) == 0
    output = capsys.readouterr()
    expected_title = 'Título da issue com quebra' if title is not None else 'Título não registrado'
    assert f'owner/project #7 — {expected_title} — aberta há ' in output.out
    assert task['id'] not in output.out
    assert not output.err


def test_cli_tasks_text_empty(database, capsys):
    assert cli.main(['tasks', '--database', str(database), '--format', 'text']) == 0
    output = capsys.readouterr()
    assert output.err == ''
    assert output.out == 'Em andamento\nNenhuma tarefa.\n\nParadas ou aguardando\nNenhuma tarefa.\n'


def test_cli_deliveries_lists_and_filters_read_only(database, capsys, monkeypatch):
    expected = [
        {
            'delivery_id': 'z-pending',
            'event_type': 'issues',
            'received_at': '2026-01-02T00:00:00+00:00',
            'state': 'pending',
            'error': None,
        },
        {
            'delivery_id': 'a-processed',
            'event_type': 'push',
            'received_at': '2026-01-01T00:00:00+00:00',
            'state': 'processed',
            'error': None,
        },
        {
            'delivery_id': 'b-failed',
            'event_type': 'issues',
            'received_at': '2026-01-03T00:00:00+00:00',
            'state': 'failed',
            'error': 'normalize_delivery: ValueError',
        },
    ]
    with sqlite3.connect(database) as db:
        for item in expected:
            db.execute(
                '''INSERT INTO webhook_deliveries
                          (delivery_id, event_type, received_at, state, error, repository, payload)
                          VALUES (:delivery_id, :event_type, :received_at, :state, :error, :repository, :payload)''',
                {
                    **item,
                    'repository': 'owner/project',
                    'payload': json.dumps({'secret': TOKEN}) if item['state'] == 'pending' else None,
                },
            )
    before = database.read_bytes(), database.stat().st_mtime_ns
    original_connect = sqlite3.connect

    def connect(path, **kwargs):
        assert path.endswith('?mode=ro') and kwargs == {'uri': True}
        db = original_connect(path, **kwargs)
        db.set_authorizer(
            lambda action, *args: (
                sqlite3.SQLITE_OK if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ) else sqlite3.SQLITE_DENY
            )
        )
        return db

    monkeypatch.setattr(sqlite3, 'connect', connect)
    monkeypatch.delenv('SUPERAGENT_GITHUB_TOKEN')
    for state in (None, 'pending', 'processed', 'failed'):
        args = ['deliveries', '--database', str(database)]
        if state is not None:
            args += ['--state', state]
        assert cli.main(args) == 0
        output = capsys.readouterr()
        assert not output.err and TOKEN not in output.out
        assert json.loads(output.out) == [item for item in expected if state is None or item['state'] == state]
        assert (database.read_bytes(), database.stat().st_mtime_ns) == before


def test_cli_deliveries_empty(database, capsys):
    assert cli.main(['deliveries', '--database', str(database)]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_cli_deliveries_invalid_state_is_usage_error(tmp_path, capsys):
    database = tmp_path / 'not-created.sqlite3'
    with pytest.raises(SystemExit) as failure:
        cli.main(['deliveries', '--database', str(database), '--state', 'unknown'])
    assert failure.value.code == 2
    output = capsys.readouterr()
    assert not output.out and '--state' in output.err
    assert not database.exists()


def test_cli_deliveries_does_not_migrate_legacy_database(tmp_path, capsys):
    import superagent.common._schema as schema

    database = tmp_path / 'legacy.sqlite3'
    with sqlite3.connect(database) as db:
        db.executescript(schema.MIGRATION_V25)
    before = database.read_bytes(), database.stat().st_mtime_ns
    assert cli.main(['deliveries', '--database', str(database)]) == 1
    assert capsys.readouterr().err
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before


def test_cli_ignore_without_token_or_database(config_file, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SUPERAGENT_GITHUB_TOKEN")
    config_file.write_text(config_file.read_text().replace('"explicit"', '"ignore"'))
    path = tmp_path / "not-created.sqlite3"
    assert cli.main(["ingest", "--config", str(config_file), "--database", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ignored"
    assert "ignorada pela política" in result["message"]
    assert not path.exists()


def test_missing_token_preserves_state(config_file, database, monkeypatch, capsys):
    monkeypatch.delenv("SUPERAGENT_GITHUB_TOKEN")
    assert cli.main(["ingest", "--config", str(config_file), "--database", str(database)]) == 1
    assert "SUPERAGENT_GITHUB_TOKEN" in capsys.readouterr().err
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT cursor FROM source_state").fetchone()[0] == BASELINE.isoformat()


@pytest.mark.parametrize('value', [None, '0', '-1', '"texto"', 'true', '1.5'])
def test_ci_fix_attempts_required_positive_integer(config_file, capsys, tmp_path, value):
    config_file.write_text(
        config_file.read_text().replace(
            'ci_fix_attempts = 3\n', '' if value is None else f'ci_fix_attempts = {value}\n'
        )
    )
    database = tmp_path / 'not-created.sqlite3'
    assert cli.main(['dispatch', '--config', str(config_file), '--database', str(database)]) == 1
    assert 'ci_fix_attempts' in capsys.readouterr().err
    assert not database.exists()


def test_repository_configuration_preserves_file_order(multi_config, config_file):
    config_file.write_text(config_file.read_text() + '\n[repositories."aaa/third"]\nproject = "proj_third"\n')
    config = Config.load(config_file)
    assert config.repository_projects == (
        ('owner/project', 'proj_test'),
        ('acme/other', 'proj_other'),
        ('aaa/third', 'proj_third'),
    )


@pytest.mark.parametrize(
    'table',
    [
        '[repositories."acme/other"]',
        '[repositories."acme/other"]\nproject = "proj_other"\nunknown = true',
        '[repositories."OWNER/PROJECT"]\nproject = "proj_other"',
        '[repositories."acme/other"]\nproject = "proj_other"\n[repositories."ACME/OTHER"]\nproject = "duplicate"',
    ],
)
def test_repository_configuration_rejects_invalid_entries(config_file, table):
    config_file.write_text(config_file.read_text() + '\n' + table)
    with pytest.raises(SuperagentError):
        Config.load(config_file)


def test_requeue_requires_repository_and_selects_its_conversation(
    repository_issues,
    config_file,
    database,
    capsys,
    fake_bb,
    fake_github,
):
    config_file.write_text(
        config_file.read_text().replace('policy = "explicit"', 'policy = "router"')
        + '''
[router]
model = "anthropic:claude-haiku-5-5"
daily_event_limit = 10
cycle_event_limit = 10
input_price_per_mtok = 0
output_price_per_mtok = 0
'''
    )
    with connect(database) as db:
        db.execute("UPDATE triggers SET decision = 'ignored', reason = 'router_ignore'")
    original = rows(database, 'triggers')
    args = ['requeue', '5', '--requester', 'alice', '--config', str(config_file), '--database', str(database)]
    assert cli.main(args) == 1
    assert '--repository' in capsys.readouterr().err
    assert rows(database, 'triggers') == original
    assert cli.main([*args, '--repository', 'ACME/OTHER']) == 0
    capsys.readouterr()
    first, second = rows(database, 'triggers')
    assert first == original[0]
    assert second['conversation_url'] == 'https://api.github.com/repos/acme/other/issues/5'
    assert second['decision'] == 'router_pending'
    assert rows(database, 'router_requeues')[0]['conversation_url'] == second['conversation_url']
    assert fake_bb.calls() == fake_github.calls == []
