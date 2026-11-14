import re
import subprocess
from pathlib import Path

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
    for name in ('BB_BOOTSTRAP_B64', 'SUPERAGENT_GITHUB_TOKEN', 'ANTHROPIC_API_KEY', 'SUPERAGENT_WEBHOOK_SECRET'):
        values = re.findall(rf'^[ \t]*{name}:[ \t]*(.*)$', compose, re.MULTILINE)
        assert values == [f'${{{name}:-}}'], name
    assert '      secrets: [GIT_AUTH_TOKEN]' in compose.splitlines()
    assert '\nsecrets:\n  GIT_AUTH_TOKEN:\n    environment: SUPERAGENT_GITHUB_TOKEN\n' in compose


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
