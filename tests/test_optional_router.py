import json
import subprocess
import sys

import pytest


@pytest.fixture
def sdk_process():
    def execute(blocked, script, *args):
        setup = f'''
import importlib.abc
import socket
import sys

class BlockSDK(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {blocked!r}:
            raise ModuleNotFoundError('SDK bloqueado pelo teste', name=fullname)

sys.meta_path.insert(0, BlockSDK())

def forbidden(*args, **kwargs):
    raise AssertionError('Efeito inesperado')

socket.socket.connect = forbidden
'''
        return subprocess.run(
            [sys.executable, '-c', setup + script, *map(str, args)], capture_output=True, text=True, timeout=20
        )

    return execute


@pytest.mark.parametrize('policy', ['explicit', 'candidate', 'ignore'])
def test_commands_without_router_sdk(config_file, tmp_path, sdk_process, policy):
    config_file.write_text(config_file.read_text().replace('"explicit"', f'"{policy}"'))
    result = sdk_process(
        ('deepagents', 'langchain', 'langchain_core', 'langchain_anthropic'),
        '''
import httpx
import signal
from threading import Event
from superagent import cli

def respond(self, request):
    assert request.method == 'GET'
    assert request.url.path in ('/repos/owner/project/issues', '/repos/owner/project/issues/comments',
                                '/repos/owner/project/pulls/comments')
    return httpx.Response(200, json=[])

httpx.HTTPTransport.handle_request = respond
stopped = Event()
stopped.wait = lambda interval: signal.raise_signal(signal.SIGTERM)
cli.Event = lambda: stopped
config_args = ['--config', sys.argv[1], '--database', sys.argv[2]]
assert cli.main(['run', *config_args, '--interval', '1']) == 0
for command in ('ingest', 'route', 'dispatch'):
    assert cli.main([command, *config_args]) == 0
for command in ('sync', 'triggers', 'tasks', 'plans', 'notes'):
    assert cli.main([command, '--database', sys.argv[2]]) == 0
assert not any(name.split('.')[0] in ('deepagents', 'langchain', 'langchain_core', 'langchain_anthropic')
               for name in sys.modules)
''',
        config_file,
        tmp_path / 'core.sqlite3',
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ''
    outputs = [json.loads(line) for line in result.stdout.splitlines()]
    assert [item['step'] for item in outputs[:3]] == ['ingest', 'sync', 'dispatch']
    assert all('result' in item for item in outputs[:3])
    assert outputs[3]['status'] == ('ignored' if policy == 'ignore' else 'ingested')
    assert outputs[4] == {'status': 'disabled'}


@pytest.mark.parametrize('missing', ['deepagents', 'langchain_anthropic'])
@pytest.mark.parametrize(
    'command,extra',
    [
        ('route', []),
        ('run', ['--interval', '1']),
        ('run', ['--interval', '1', '--webhook-port', '9000', '--reconcile-interval', '60']),
    ],
)
def test_router_fails_before_effects(router_file, tmp_path, sdk_process, missing, command, extra):
    database = tmp_path / 'not-created.sqlite3'
    result = sdk_process(
        (missing,),
        '''
import os
import sqlite3
from superagent import cli

os.environ['SUPERAGENT_WEBHOOK_SECRET'] = 'test-secret'
sqlite3.connect = forbidden
cli.ingest = forbidden
cli.WebhookServer = forbidden
cli.signal.signal = forbidden
raise SystemExit(cli.main(sys.argv[1:]))
''',
        command,
        '--config',
        router_file,
        '--database',
        database,
        *extra,
    )
    assert result.returncode == 1
    assert result.stdout == ''
    assert 'grupo router' in result.stderr
    assert 'uv sync --group router' in result.stderr
    assert 'Traceback' not in result.stderr
    assert not database.exists()


def test_unrelated_import_error_is_preserved(sdk_process):
    result = sdk_process(
        ('langchain_core',),
        '''
from superagent.triage._route import require_router_dependencies
require_router_dependencies()
''',
    )
    assert result.returncode == 1
    assert 'ModuleNotFoundError' in result.stderr
    assert 'grupo router' not in result.stderr
