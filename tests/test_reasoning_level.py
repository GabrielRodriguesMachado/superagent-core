import pytest
from conftest import comment, dispatch_effects
from helpers import issue

from superagent.common._config import Config, SuperagentError
from superagent.dispatch._cycle import dispatch


@pytest.mark.parametrize('approval', ['before_code', 'at_pr'])
@pytest.mark.parametrize('level', [None, 'high', 'custom-level'])
def test_reasoning_level_only_changes_spawn(config_file, database, run_cycle, fake_bb, level, approval):
    config_file.write_text(config_file.read_text().replace('approval = "before_code"', f'approval = "{approval}"'))
    if level is not None:
        config_file.write_text(config_file.read_text().replace('[bb]', f'[bb]\nreasoning_level = "{level}"'))
    config = Config.load(config_file)
    assert config.bb.reasoning_level == level
    run_cycle([issue()])
    dispatch(config, database)
    (sent,) = fake_bb.calls(['thread', 'spawn'])
    args = sent['args']
    if level is None:
        assert '--reasoning-level' not in args
    else:
        index = args.index('--reasoning-level')
        assert args[index : index + 2] == ['--reasoning-level', level]
        args = args[:index] + args[index + 2 :]
    assert args[: args.index('--title')] == [
        'thread',
        'spawn',
        '--project',
        'proj_test',
        '--machine',
        'dev-mac',
        '--new-environment',
        'worktree',
        '--base-branch',
        'origin/main',
        '--provider',
        'claude-code',
        '--model',
        'claude-haiku-5-5',
        '--permission-mode',
        'accept-edits',
        *(['--plan'] if approval == 'before_code' else []),
    ]
    run_cycle(comments=[comment(body='Acrescente outro caso.')])
    dispatch(config, database)
    (tell,) = fake_bb.calls(['thread', 'tell'])
    assert tell['args'] == [
        'thread',
        'tell',
        'thr_test_1',
        '--mode',
        'queue' if approval == 'before_code' else 'auto',
        *(['--plan'] if approval == 'before_code' else []),
        '--message-file',
        '-',
        '--json',
    ]


def test_service_tier_only_changes_worker_spawn(config_file, database, run_cycle, fake_bb):
    config_file.write_text(config_file.read_text().replace('[bb]', '[bb]\nservice_tier = "fast"'))
    config = Config.load(config_file)
    run_cycle([issue()])
    dispatch(config, database)
    (spawn,) = fake_bb.calls(['thread', 'spawn'])
    args = spawn['args']
    assert '--service-tier' in args
    assert args[args.index('--service-tier') + 1] == 'fast'

    run_cycle(comments=[comment(body='Acrescente outro caso.')])
    dispatch(config, database)
    (tell,) = fake_bb.calls(['thread', 'tell'])
    assert '--service-tier' not in tell['args']
    receipts = {row['kind']: row['receipt'] for row in dispatch_effects(database) if row['state'] == 'accepted'}
    assert receipts['spawn'] == tell['args'][2]
    assert receipts['tell'] is not None


@pytest.mark.parametrize(
    'value', ['""', '"high level"', '" high"', '"high "', '"high\\tlevel"', '2', 'true', '[]', '{}']
)
def test_invalid_reasoning_level(config_file, fake_bb, value):
    config_file.write_text(config_file.read_text().replace('[bb]', f'[bb]\nreasoning_level = {value}'))
    with pytest.raises(SuperagentError, match='Configuração TOML inválida.*bb.reasoning_level'):
        Config.load(config_file)
    assert fake_bb.calls() == []


@pytest.mark.parametrize('value', ['""', '"fast mode"', '2'])
def test_invalid_service_tier(config_file, fake_bb, value):
    config_file.write_text(config_file.read_text().replace('[bb]', f'[bb]\nservice_tier = {value}'))
    with pytest.raises(SuperagentError, match='Configuração TOML inválida.*bb.service_tier'):
        Config.load(config_file)
    assert fake_bb.calls() == []
