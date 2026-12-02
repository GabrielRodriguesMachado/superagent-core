import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / 'deploy' / 'vps'


def test_vps_scripts_have_valid_shell_syntax():
    for name in ('start.sh', 'bb-shim.sh'):
        result = subprocess.run(['sh', '-n', str(DEPLOY / name)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def test_vps_compose_references_scripts():
    compose = (DEPLOY / 'compose.yml').read_text()
    assert '    entrypoint: ["sh", "/config/start.sh"]' in compose.splitlines()
    for source, name in (('start', 'start.sh'), ('bb_shim', 'bb-shim.sh')):
        assert f'      - source: {source}\n        target: /config/{name}\n' in compose
        assert f'  {source}:\n    file: ./{name}\n' in compose
        assert (DEPLOY / name).is_file()


def test_vps_compose_uses_environment_references_for_secrets():
    compose = (DEPLOY / 'compose.yml').read_text()
    environment = compose.split('    environment:\n', 1)[1].split('    configs:\n', 1)[0]
    assert 'SUPERAGENT_BUILD_TOKEN' not in environment
    for name in (
        'BB_BOOTSTRAP_B64',
        'SUPERAGENT_GITHUB_TOKEN',
        'ANTHROPIC_API_KEY',
        'SUPERAGENT_WEBHOOK_SECRET',
        'SUPERAGENT_BB_SECRET',
        'SUPERAGENT_MEMORY_READ_TOKEN',
        'SUPERAGENT_OAUTH_CLIENT_ID',
        'SUPERAGENT_OAUTH_CLIENT_SECRET',
    ):
        values = re.findall(rf'^[ \t]*{name}:[ \t]*(.*)$', environment, re.MULTILINE)
        assert values == [f'${{{name}:-}}'], name
    assert '      secrets: [GIT_AUTH_TOKEN]' in compose.splitlines()
    assert '\nsecrets:\n  GIT_AUTH_TOKEN:\n    environment: SUPERAGENT_BUILD_TOKEN\n' in compose


def test_vps_compose_uses_environment_reference_for_commit():
    compose = (DEPLOY / 'compose.yml').read_text()
    values = re.findall(r'^      SUPERAGENT_COMMIT:[ \t]*(.*)$', compose, re.MULTILINE)
    assert values == ['${SUPERAGENT_COMMIT:-}']


def test_vps_backups_have_persistent_volume_and_run_option():
    compose = (DEPLOY / 'compose.yml').read_text()
    assert '      - nucleo_copias:/backups' in compose.splitlines()
    assert '  nucleo_copias:' in compose.split('\nvolumes:\n')[1].splitlines()
    start = (DEPLOY / 'start.sh').read_text().replace('\\\n', '')
    command = next(line for line in start.splitlines() if line.startswith('exec /app/.venv/bin/python'))
    assert '-m superagent.cli run ' in command
    assert '--backup-dir /backups' in command


@pytest.mark.parametrize('sha', ['0123456789abcdef' * 2 + '01234567', 'ABCDEF0123456789' * 2 + 'ABCDEF01'])
def test_vps_render_embeds_scripts_and_preserves_remaining_compose(tmp_path, sha):
    result = subprocess.run(
        [sys.executable, str(DEPLOY / 'render.py'), sha], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ''
    rendered = result.stdout
    assert f'      context: https://github.com/GabrielRodriguesMachado/superagent-core.git#{sha}\n' in rendered
    assert f'      SUPERAGENT_COMMIT: {sha}\n' in rendered
    assert 'file:' not in rendered
    assert '${BB_REMOTE_URL}' in rendered
    for source, name in (('start', 'start.sh'), ('bb_shim', 'bb-shim.sh')):
        match = re.search(rf'  {source}:\n    content: \|\n((?:      [^\n]*\n)+)', rendered)
        assert match is not None, name
        embedded = ''.join(line.removeprefix('      ') for line in match[1].splitlines(keepends=True))
        assert '$$' in embedded
        assert re.search(r'(?<!\$)\$(?!\$)', embedded) is None
        assert embedded.replace('$$', '$') == (DEPLOY / name).read_text()
        rendered = rendered.replace(match[0], f'  {source}:\n    file: ./{name}\n', 1)
    original = (DEPLOY / 'compose.yml').read_text()
    expected = original.replace('#main', f'#{sha}').replace('${SUPERAGENT_COMMIT:-}', sha)
    assert rendered == expected


@pytest.mark.parametrize('args', [[], ['a' * 39], ['a' * 41], ['g' * 40], ['a' * 39 + '\n'], ['a' * 40, 'extra']])
def test_vps_render_rejects_invalid_sha(args):
    result = subprocess.run([sys.executable, str(DEPLOY / 'render.py'), *args], capture_output=True, text=True)
    assert result.returncode == 1
    assert result.stdout == ''
    assert '40 caracteres hexadecimais' in result.stderr


def test_vps_bb_version_is_a_build_argument_with_existing_default():
    compose = (DEPLOY / 'compose.yml').read_text()
    assert '      args:\n        BB_APP_VERSION: ${BB_APP_VERSION:-0.50.1}\n' in compose
    dockerfile = (DEPLOY.parents[1] / 'Dockerfile').read_text()
    bb_build = dockerfile.split('\nFROM ', 1)[0]
    assert 'ARG BB_APP_VERSION=0.50.1\n' in bb_build
    assert 'RUN npm install -g "bb-app@${BB_APP_VERSION}"\n' in bb_build


@pytest.mark.parametrize(
    'secret',
    [
        'SUPERAGENT_MEMORY_READ_TOKEN',
        'SUPERAGENT_OAUTH_CLIENT_SECRET',
        'SUPERAGENT_LINEAR_API_KEY',
        'SUPERAGENT_BB_SECRET',
    ],
)
def test_vps_daemon_does_not_inherit_secret_but_parent_keeps_it(tmp_path, secret):
    bb_app = tmp_path / 'bb-app'
    bb_app.write_text(f'#!/bin/sh\nprintf "daemon:%s\\n" "${{{secret}-ausente}}"\n')
    bb_app.chmod(0o755)
    start = (DEPLOY / 'start.sh').read_text().replace('\\\n', '')
    command = next(line for line in start.splitlines() if line.startswith('env '))
    assert 'bb-app host-daemon ' in command
    result = subprocess.run(
        ['sh', '-c', command + f'\nwait\nprintf "parent:%s\\n" "${secret}"'],
        env={
            'PATH': f'{tmp_path}{os.pathsep}{os.defpath}',
            secret: 'presente',
            'BB_HOST_DAEMON_PORT': '38888',
            'BB_REMOTE_URL': 'https://bb.invalid',
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == 'daemon:ausente\nparent:presente\n'
    assert f'unset {secret}' not in start
