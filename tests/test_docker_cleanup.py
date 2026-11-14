import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('target', ['app-core', 'app', 'tests'])
def test_docker_target_declares_project_label(target):
    stages = re.split(r'(?m)^FROM ', (ROOT / 'Dockerfile').read_text())[1:]
    (stage,) = [stage for stage in stages if stage.splitlines()[0].endswith(f' AS {target}')]
    assert 'LABEL io.superagent.project=superagent-core' in stage.splitlines()


@pytest.fixture
def run_teardown(tmp_path):
    script = tmp_path / '.bb-env-teardown.sh'
    source = (ROOT / script.name).read_text()
    directories = [
        tmp_path / 'path',
        tmp_path / 'home/.docker/bin',
        tmp_path / 'usr/local/bin',
        tmp_path / 'opt/homebrew/bin',
    ]
    # Redireciona apenas os caminhos absolutos para nunca acessar o Docker do host.
    for original, isolated in zip(['/usr/local/bin', '/opt/homebrew/bin'], directories[2:]):
        assert original in source
        source = source.replace(original, f'"{isolated}"')
    script.write_text(source)
    script.chmod((ROOT / script.name).stat().st_mode & 0o777)
    for directory in directories:
        directory.mkdir(parents=True)
    state_path = tmp_path / 'docker.json'

    def run(locations=(0,), failure=None):
        state_path.write_text(
            json.dumps(
                {
                    'images': {
                        'unused': {'label': 'superagent-core', 'container': None},
                        'running': {'label': 'superagent-core', 'container': 'running'},
                        'stopped': {'label': 'superagent-core', 'container': 'exited'},
                        'unlabelled': {'label': None, 'container': None},
                        'other': {'label': 'other-project', 'container': None},
                    },
                    'calls': [],
                    'removed': [],
                    'failure': failure,
                }
            )
        )
        for location in locations:
            executable = directories[location] / 'docker'
            executable.write_text(
                f'#!{sys.executable}\n'
                + '''
import json
import os
from pathlib import Path
import sys

path = Path(os.environ['FAKE_DOCKER_STATE'])
state = json.loads(path.read_text())
args = sys.argv[1:]
state['calls'].append({'executable': sys.argv[0], 'args': args})
path.write_text(json.dumps(state))
if state['failure']:
    print(state['failure'], file=sys.stderr)
    sys.exit(1)
if args[:2] != ['image', 'prune']:
    sys.exit(2)
label = None
if '--filter' in args:
    value = args[args.index('--filter') + 1]
    prefix = 'label=io.superagent.project='
    if not value.startswith(prefix):
        sys.exit(2)
    label = value[len(prefix):]
for image_id, image in list(state['images'].items()):
    if image['container'] is None and (label is None or image['label'] == label):
        state['removed'].append(image_id)
        del state['images'][image_id]
path.write_text(json.dumps(state))
'''
            )
            executable.chmod(0o755)
        result = subprocess.run(
            [str(script)],
            capture_output=True,
            text=True,
            env={
                'PATH': str(directories[0]),
                'HOME': str(tmp_path / 'home'),
                'FAKE_DOCKER_STATE': str(state_path),
            },
        )
        return result, json.loads(state_path.read_text()), directories

    return run


def test_teardown_removes_only_unused_project_images(run_teardown):
    result, state, directories = run_teardown()
    assert result.returncode == 0
    assert 'concluída' in result.stdout
    assert state['removed'] == ['unused']
    assert set(state['images']) == {'running', 'stopped', 'unlabelled', 'other'}
    assert state['calls'] == [
        {
            'executable': str(directories[0] / 'docker'),
            'args': ['image', 'prune', '--all', '--force', '--filter', 'label=io.superagent.project=superagent-core'],
        }
    ]


@pytest.mark.parametrize('first_available', range(4))
def test_teardown_searches_docker_in_order(run_teardown, first_available):
    result, state, directories = run_teardown(locations=range(first_available, 4))
    assert result.returncode == 0
    assert state['removed'] == ['unused']
    (call,) = state['calls']
    assert call['executable'] == str(directories[first_available] / 'docker')


def test_teardown_without_docker_succeeds(run_teardown):
    result, state, _ = run_teardown(locations=())
    assert result.returncode == 0
    assert 'docker não encontrado' in result.stdout
    assert state['calls'] == []
    assert state['removed'] == []


@pytest.mark.parametrize('failure', ['Cannot connect to the Docker daemon', 'Image removal failed'])
def test_teardown_docker_failure_does_not_block_cleanup(run_teardown, failure):
    result, state, _ = run_teardown(failure=failure)
    assert result.returncode == 0
    assert 'Limpeza de imagens falhou' in result.stdout
    assert failure in result.stderr
    assert len(state['calls']) == 1
    assert state['removed'] == []
