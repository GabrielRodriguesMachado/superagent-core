import json
import tomllib
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

import superagent.common._config_cli as config_cli
from superagent.cli import main
from superagent.common._config import INVALID_CONFIG, Config, SuperagentError


def test_show_and_check(config_file, capsys):
    args = ["--config", str(config_file)]
    content = config_file.read_bytes()
    assert main(["config", "show", *args]) == 0
    assert json.loads(capsys.readouterr().out) == tomllib.loads(content.decode())
    assert main(["config", "check", *args]) == 0
    assert config_file.read_bytes() == content
    config_file.write_text("approval = 3")
    assert main(["config", "check", *args]) == 1
    assert "github.ci_fix_attempts" in capsys.readouterr().err


def test_config_guardrails_set_and_unset(multi_config):
    path = multi_config.path
    args = ["config", "guardrails"]
    config_option = ["--config", str(path)]
    assert main([*args, "set", *config_option, "OWNER/PROJECT", ".github", "*conftest.py"]) == 0
    assert main([*args, "set", *config_option, "ACME/OTHER"]) == 0
    assert Config.load(path).guardrails == {"owner/project": (".github", "*conftest.py"), "acme/other": ()}
    data = tomllib.loads(path.read_text())
    assert data["guardrails"] == [".github", "*conftest.py"]
    assert data["repositories"]["acme/other"] == {"project": "proj_other", "guardrails": []}
    original = path.read_bytes()
    assert main([*args, "set", *config_option, "acme/other", ""]) == 1
    assert path.read_bytes() == original
    assert main([*args, "unset", *config_option, "acme/other"]) == 0
    assert Config.load(path).guardrails == {"owner/project": (".github", "*conftest.py")}
    assert main([*args, "unset", *config_option, "owner/project"]) == 0
    assert Config.load(path).guardrails == {}
    assert tomllib.loads(path.read_text())["repositories"]["acme/other"] == {"project": "proj_other"}


@pytest.mark.parametrize("repository", ["owner/project", "acme/other"])
def test_config_screen_paths_set_and_unset(multi_config, repository, capsys):
    path = multi_config.path
    path.write_text(path.read_text().replace(repository, repository.upper()))
    args = ["config", "screen-paths"]
    target = ["--config", str(path), repository]
    expected = tomllib.loads(path.read_text())
    settings = expected if repository == "owner/project" else expected["repositories"][repository.upper()]

    for paths in (["web", "*.tsx"], []):
        before = settings.get("screen_paths")
        assert main([*args, "set", *target, *paths]) == 0
        assert json.loads(capsys.readouterr().out) == {"antes": before, "depois": paths}
        settings["screen_paths"] = paths
        assert tomllib.loads(path.read_text()) == expected
        assert Config.load(path).screen_paths == {repository: tuple(paths)}

    assert main([*args, "unset", *target]) == 0
    assert json.loads(capsys.readouterr().out) == {"antes": [], "depois": None}
    del settings["screen_paths"]
    assert tomllib.loads(path.read_text()) == expected
    assert Config.load(path).screen_paths == {}

    assert main([*args, "unset", *target]) == 0
    assert capsys.readouterr().out == "Nada mudou.\n"


@pytest.mark.parametrize("root", [True, False])
@pytest.mark.parametrize("value", ['"web"', '["web", false]', '[""]', '["  "]'])
def test_config_screen_paths_rejects_invalid_toml(multi_config, root, value, capsys):
    path = multi_config.path
    entry = f"screen_paths = {value}\n"
    content = path.read_text()
    path.write_text(entry + content if root else content + entry)
    original = path.read_bytes()
    assert main(["config", "check", "--config", str(path)]) == 1
    assert "screen_paths" in capsys.readouterr().err
    assert path.read_bytes() == original


@pytest.mark.parametrize("value", ["", "  "])
def test_config_screen_paths_rejects_invalid_cli_value(multi_config, value, capsys):
    path = multi_config.path
    original = path.read_bytes()
    assert main(["config", "screen-paths", "set", "--config", str(path), "acme/other", value]) == 1
    assert "screen_paths" in capsys.readouterr().err
    assert path.read_bytes() == original


def test_config_screen_paths_rejects_unknown_repository(multi_config, capsys):
    path = multi_config.path
    original = path.read_bytes()
    target = ["--config", str(path), "acme/unknown"]
    for operation, paths in (("set", ["web"]), ("unset", [])):
        assert main(["config", "screen-paths", operation, *target, *paths]) == 1
        assert "Repositório não configurado." in capsys.readouterr().err
        assert path.read_bytes() == original


def test_evidence_config(multi_config):
    data = tomllib.loads(multi_config.path.read_text())
    for repository, settings in (("owner/project", data), ("acme/other", data["repositories"]["acme/other"])):
        assert Config.from_toml(data).evidence.get(repository, False) is False
        for enabled in (True, False):
            settings["evidence"] = enabled
            assert Config.from_toml(data).evidence[repository] is enabled
        settings["evidence"] = 1
        with pytest.raises(SuperagentError, match="evidence"):
            Config.from_toml(data)
        del settings["evidence"]


@pytest.mark.parametrize("repository", ["owner/project", "acme/other"])
def test_config_evidence_set_and_unset(multi_config, repository, capsys):
    path = multi_config.path
    args = ["config", "evidence"]
    target = ["--config", str(path), repository.upper()]
    expected = tomllib.loads(path.read_text())
    settings = expected if repository == "owner/project" else expected["repositories"][repository]

    for value, before, after in (("true", None, True), ("false", True, False)):
        assert main([*args, "set", *target, value]) == 0
        assert json.loads(capsys.readouterr().out) == {"antes": before, "depois": after}
        settings["evidence"] = after
        assert tomllib.loads(path.read_text()) == expected
        assert Config.load(path).evidence == {repository: after}

    assert main([*args, "set", *target, "false"]) == 0
    assert capsys.readouterr().out == "Nada mudou.\n"

    assert main([*args, "unset", *target]) == 0
    assert json.loads(capsys.readouterr().out) == {"antes": False, "depois": None}
    del settings["evidence"]
    assert tomllib.loads(path.read_text()) == expected
    assert Config.load(path).evidence == {}


def test_config_evidence_rejects_invalid_value(multi_config):
    path = multi_config.path
    original = path.read_bytes()
    with pytest.raises(SystemExit) as error:
        main(["config", "evidence", "set", "--config", str(path), "acme/other", "1"])
    assert error.value.code == 2
    assert path.read_bytes() == original


def test_config_evidence_rejects_unknown_repository(multi_config, capsys):
    path = multi_config.path
    original = path.read_bytes()
    target = ["--config", str(path), "acme/unknown"]
    for operation in (["set", *target, "true"], ["unset", *target]):
        assert main(["config", "evidence", *operation]) == 1
        assert "Repositório não configurado." in capsys.readouterr().err
        assert path.read_bytes() == original


@pytest.mark.parametrize('repository', ['owner/project', 'acme/other'])
def test_config_require_mention(router_file, repository):
    router_file.write_text(router_file.read_text() + '\n[repositories."acme/other"]\nproject = "proj_other"\n')
    target = ['--config', str(router_file), repository.upper()]
    command = ['config', 'require-mention']
    data = tomllib.loads(router_file.read_text())
    settings = data if repository == 'owner/project' else data['repositories'][repository]
    assert Config.load(router_file).require_mention == {}
    settings['require_mention'] = 1
    with pytest.raises(SuperagentError, match='require_mention'):
        Config.from_toml(data)
    for value in ('true', 'false'):
        assert main([*command, 'set', *target, value]) == 0
        settings['require_mention'] = value == 'true'
        assert tomllib.loads(router_file.read_text()) == data
        assert Config.load(router_file).require_mention == {repository: value == 'true'}
    assert main([*command, 'unset', *target]) == 0
    assert Config.load(router_file).require_mention == {}


@pytest.mark.parametrize('repository', ['owner/project', 'acme/other'])
def test_require_mention_requires_router(multi_config, repository, capsys):
    path = multi_config.path
    target = ['--config', str(path), repository]
    command = ['config', 'require-mention', 'set', *target]
    assert main([*command, 'false']) == 0
    before = path.read_bytes()
    assert main([*command, 'true']) == 1
    assert 'require_mention' in capsys.readouterr().err
    assert path.read_bytes() == before


@pytest.mark.parametrize("value", [".github", ["ok", False], [""], ["  "], None])
def test_config_guardrails_rejects_invalid_list(multi_config, value):
    data = tomllib.loads(multi_config.path.read_text())
    additional = data["repositories"]["acme/other"]
    for settings in (data, additional):
        settings["guardrails"] = value
        with pytest.raises(SuperagentError, match="guardrails"):
            Config.from_toml(data)
        del settings["guardrails"]


def test_config_merge_policy_set_and_unset(multi_config):
    path = multi_config.path
    options = ["--config", str(path)]
    for repository in ("OWNER/PROJECT", "ACME/OTHER"):
        assert main(["config", "merge-policy", "set", *options, repository, "report"]) == 0
    data = tomllib.loads(path.read_text())
    assert data["merge_policy"] == "report"
    assert data["repositories"]["acme/other"]["merge_policy"] == "report"
    assert Config.load(path).merge_policy == {"owner/project": "report", "acme/other": "report"}

    original = path.read_bytes()
    assert main(["config", "merge-policy", "set", *options, "acme/other", "invalid"]) == 1
    assert path.read_bytes() == original
    assert main(["config", "merge-policy", "unset", *options, "ACME/OTHER"]) == 0
    assert Config.load(path).merge_policy == {"owner/project": "report"}
    assert main(["config", "merge-policy", "unset", *options, "OWNER/PROJECT"]) == 0
    assert Config.load(path).merge_policy == {}


@pytest.mark.parametrize("value", ["", False, 1, ["report"], None])
def test_config_rejects_invalid_merge_policy(multi_config, value):
    data = tomllib.loads(multi_config.path.read_text())
    for settings in (data, data["repositories"]["acme/other"]):
        settings["merge_policy"] = value
        with pytest.raises(SuperagentError, match="merge_policy"):
            Config.from_toml(data)
        del settings["merge_policy"]


def test_config_merge_policy_can_enable_merge(multi_config):
    path = multi_config.path
    for repository in ("owner/project", "acme/other"):
        assert main(["config", "merge-policy", "set", "--config", str(path), repository, "merge"]) == 0
    assert Config.load(path).merge_policy == {"owner/project": "merge", "acme/other": "merge"}


def test_config_show_path_from_environment(config_file, monkeypatch, capsys, tmp_path):
    args = ["config", "show"]
    expected = tomllib.loads(config_file.read_text())
    monkeypatch.setenv("SUPERAGENT_CONFIG", str(config_file))
    monkeypatch.setenv("SUPERAGENT_DATABASE", str(tmp_path / "missing.sqlite3"))
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == expected

    monkeypatch.setenv("SUPERAGENT_CONFIG", str(tmp_path / "missing.toml"))
    assert main([*args, "--config", str(config_file)]) == 0
    assert json.loads(capsys.readouterr().out) == expected

    monkeypatch.delenv("SUPERAGENT_CONFIG")
    monkeypatch.delenv("SUPERAGENT_DATABASE")
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2
    assert "the following arguments are required: --config" in capsys.readouterr().err


@pytest.mark.parametrize(
    "key,text,value",
    [
        ("bb.model", "novo-modelo", "novo-modelo"),
        ("github.ci_fix_attempts", "7", 7),
        ("machines.dev-mac.network", "true", True),
        ("watchdog.turn_minutes", "60", 60),
    ],
)
def test_set(config_file, capsys, key, text, value):
    original = config_file.read_bytes()
    expected = tomllib.loads(original.decode())
    table = expected
    *parents, name = key.split(".")
    for part in parents:
        table = table[part]
    before = table.get(name)
    table[name] = value
    assert main(["config", "set", "--config", str(config_file), key, text]) == 0
    assert json.loads(capsys.readouterr().out) == {key: {"antes": before, "depois": value}}
    assert tomllib.loads(config_file.read_text()) == expected
    (backup,) = config_file.parent.glob("config.toml.*.bak")
    datetime.strptime(backup.name, "config.toml.%Y%m%dT%H%M%S.%fZ.bak")
    assert backup.read_bytes() == original


def test_set_keeps_five_newest_backups(config_file, monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.side_effect = [datetime(2026, 1, day, tzinfo=UTC) for day in (1, 3, 4, 5, 6, 7, 2)]
    monkeypatch.setattr(config_cli, "datetime", clock)
    neighbor = config_file.with_name("config.toml.99999999T999999.999999Z.bak")
    neighbor.write_text("arquivo vizinho")

    args = ["config", "set", "--config", str(config_file), "bb.model"]
    for index in range(7):
        assert main([*args, f"modelo-{index}"]) == 0

    assert {path.name for path in config_file.parent.glob("config.toml.*.bak")} == {
        neighbor.name,
        *(f"config.toml.202601{day:02d}T000000.000000Z.bak" for day in range(3, 8)),
    }
    assert neighbor.read_text() == "arquivo vizinho"


def test_set_and_remove_machine_offline_minutes(config_file, capsys):
    key = 'watchdog.machine_offline_minutes'
    args = ['config', 'set', '--config', str(config_file), key]
    original = tomllib.loads(config_file.read_text())
    assert main([*args, '0']) == 1
    assert tomllib.loads(config_file.read_text()) == original
    assert main([*args, '15']) == 0
    assert Config.load(config_file).machine_offline_minutes == 15
    assert main([*args, 'null']) == 1
    assert main(['config', 'unset', '--config', str(config_file), key]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {'antes': 15, 'depois': None}
    assert tomllib.loads(config_file.read_text()) == original
    assert Config.load(config_file).machine_offline_minutes is None


def test_set_and_remove_bb_offline_minutes(config_file):
    path = ['--config', str(config_file)]
    key = 'watchdog.bb_offline_minutes'
    args = ['config', 'set', *path, key]
    original = tomllib.loads(config_file.read_text())
    for invalid in ('0', '-1', 'true'):
        assert main([*args, invalid]) == 1
        assert tomllib.loads(config_file.read_text()) == original
    assert main([*args, '5']) == 0
    assert Config.load(config_file).bb_offline_minutes == 5
    assert main(['config', 'unset', *path, key]) == 0
    assert tomllib.loads(config_file.read_text()) == original
    assert Config.load(config_file).bb_offline_minutes is None


def test_set_and_remove_inactivity_settings(config_file):
    path = ['--config', str(config_file)]
    awaiting = 'watchdog.close_awaiting_reply_minutes'
    pending = 'watchdog.close_pending_plan_minutes'
    notice = 'watchdog.close_notice_minutes'
    original = config_file.read_bytes()

    assert Config.load(config_file).close_notice_minutes == 1440
    assert main(['config', 'set', *path, awaiting, '1440']) == 1
    assert main(['config', 'set', *path, awaiting, '1800', pending, '1900', notice, '1850']) == 1
    assert main(['config', 'set', *path, notice, '0']) == 1
    assert main(['config', 'set', *path, pending, '0']) == 1
    assert config_file.read_bytes() == original

    assert main(['config', 'set', *path, awaiting, '1800', pending, '1900', notice, '1200']) == 0
    settings = Config.load(config_file)
    assert settings.close_awaiting_reply_minutes == 1800
    assert settings.close_pending_plan_minutes == 1900
    assert settings.close_notice_minutes == 1200
    for key in (notice, awaiting, pending):
        assert main(['config', 'unset', *path, key]) == 0
    assert tomllib.loads(config_file.read_text()) == tomllib.loads(original.decode())
    settings = Config.load(config_file)
    assert settings.close_awaiting_reply_minutes is None
    assert settings.close_pending_plan_minutes is None
    assert settings.close_notice_minutes == 1440


def test_set_and_remove_stale_pr_closure(config_file):
    args = ['--config', str(config_file)]
    close = 'watchdog.close_stale_pr_minutes'
    stale = 'watchdog.pr_stale_minutes'
    notice = 'watchdog.close_notice_minutes'
    original = config_file.read_bytes()

    assert Config.load(config_file).close_stale_pr_minutes is None
    assert main(['config', 'set', *args, close, '1800']) == 1
    for value in ('0', '-1', 'true', '1.5', 'texto'):
        assert main(['config', 'set', *args, stale, '600', close, value]) == 1
    for lead in ('1800', '1801'):
        assert main(['config', 'set', *args, stale, '600', close, '1800', notice, lead]) == 1
    assert config_file.read_bytes() == original

    assert main(['config', 'set', *args, stale, '600', close, '1800']) == 0
    assert Config.load(config_file).close_stale_pr_minutes == 1800
    assert main(['config', 'unset', *args, stale]) == 1
    assert main(['config', 'unset', *args, close]) == 0
    assert Config.load(config_file).close_stale_pr_minutes is None
    assert Config.load(config_file).pr_stale_minutes == 600
    assert 'close_stale_pr_minutes' not in tomllib.loads(config_file.read_text())['watchdog']


def test_set_creates_review_section(config_file, capsys):
    original = config_file.read_bytes()
    expected = tomllib.loads(original.decode())
    assert "review" not in expected
    expected["review"] = {"provider": "codex", "model": "meu-modelo"}
    args = ["config", "set", "--config", str(config_file)]
    assert main([*args, "review.provider", "codex", "review.model", "meu-modelo"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "review.provider": {"antes": None, "depois": "codex"},
        "review.model": {"antes": None, "depois": "meu-modelo"},
    }
    assert tomllib.loads(config_file.read_text()) == expected
    (backup,) = config_file.parent.glob("config.toml.*.bak")
    datetime.strptime(backup.name, "config.toml.%Y%m%dT%H%M%S.%fZ.bak")
    assert backup.read_bytes() == original


def test_review_wait_for_ci_config(config_file):
    config_file.write_text(config_file.read_text() + '\n[review]\nprovider = "codex"\nmodel = "meu-modelo"\n')
    args = ["--config", str(config_file)]
    assert Config.load(config_file).review.wait_for_ci is False
    for value in ("true", "false"):
        assert main(["config", "set", *args, "review.wait_for_ci", value]) == 0
        assert tomllib.loads(config_file.read_text())["review"]["wait_for_ci"] is (value == "true")
        assert Config.load(config_file).review.wait_for_ci is (value == "true")
    config_file.write_text(config_file.read_text().replace("wait_for_ci = false", 'wait_for_ci = "false"'))
    assert main(["config", "check", *args]) == 1


def test_review_follow_up_limit_config(config_file):
    config_file.write_text(config_file.read_text() + '\n[review]\nprovider = "codex"\nmodel = "meu-modelo"\n')
    args = ["--config", str(config_file)]
    assert Config.load(config_file).review.follow_up_limit == 0
    assert main(["config", "set", *args, "review.follow_up_limit", "2"]) == 0
    assert tomllib.loads(config_file.read_text())["review"]["follow_up_limit"] == 2
    assert Config.load(config_file).review.follow_up_limit == 2
    valid = config_file.read_text()
    for invalid in ("-1", "1.5", "true", '"2"'):
        config_file.write_text(valid.replace("follow_up_limit = 2", f"follow_up_limit = {invalid}"))
        assert main(["config", "check", *args]) == 1
    config_file.write_text(valid)
    assert main(["config", "unset", *args, "review.follow_up_limit"]) == 0
    assert Config.load(config_file).review.follow_up_limit == 0


def test_set_batch_refuses_invalid_pair(config_file, capsys):
    original = config_file.read_bytes()
    files = set(config_file.parent.iterdir())
    args = ["config", "set", "--config", str(config_file)]
    assert main([*args, "bb.model", "novo-modelo", "github.ci_fix_attempts", "x"]) == 1
    assert "Valor inválido para github.ci_fix_attempts." in capsys.readouterr().err
    assert config_file.read_bytes() == original
    assert set(config_file.parent.iterdir()) == files


@pytest.mark.parametrize(
    "arguments,message",
    [
        (["bb.model", "novo-modelo", "github.ci_fix_attempts"], "pares CHAVE VALOR"),
        (["bb.model", "novo-modelo", "bb.model", "outro-modelo"], "mesma chave"),
    ],
)
def test_set_refuses_invalid_arguments(config_file, capsys, arguments, message):
    original = config_file.read_bytes()
    files = set(config_file.parent.iterdir())
    assert main(["config", "set", "--config", str(config_file), *arguments]) == 1
    assert message in capsys.readouterr().err
    assert config_file.read_bytes() == original
    assert set(config_file.parent.iterdir()) == files


def test_unset(config_file, capsys):
    config_file.write_text('page_public_url = "https://time.example"\n' + config_file.read_text())
    args = ["config", "unset", "--config", str(config_file)]
    assert main([*args, "page_public_url"]) == 0
    assert "page_public_url" not in tomllib.loads(config_file.read_text())
    assert json.loads(capsys.readouterr().out) == {"antes": "https://time.example", "depois": None}
    before = config_file.read_bytes()
    assert main([*args, "bb.model"]) == 1
    assert "obrigatória" in capsys.readouterr().err
    assert config_file.read_bytes() == before


def test_quick_follow_up_set_and_unset(config_file):
    options = ["--config", str(config_file)]
    key = "quick_follow_up"
    assert Config.load(config_file).quick_follow_up is True
    for text, value in (("false", False), ("true", True)):
        assert main(["config", "set", *options, key, text]) == 0
        assert tomllib.loads(config_file.read_text())[key] is value
        assert Config.load(config_file).quick_follow_up is value
    assert main(["config", "unset", *options, key]) == 0
    assert key not in tomllib.loads(config_file.read_text())
    assert Config.load(config_file).quick_follow_up is True


def test_quick_follow_up_rejects_non_boolean_cli(config_file, capsys):
    original = config_file.read_bytes()
    assert main(["config", "set", "--config", str(config_file), "quick_follow_up", "1"]) == 1
    assert capsys.readouterr().err.strip() == "Valor inválido para quick_follow_up."
    assert config_file.read_bytes() == original


def test_quick_follow_up_rejects_non_boolean_toml(config_file, capsys):
    config_file.write_text("quick_follow_up = 1\n" + config_file.read_text())
    assert main(["config", "check", "--config", str(config_file)]) == 1
    assert capsys.readouterr().err.strip() == INVALID_CONFIG


def test_set_and_unset_service_tier(config_file, capsys):
    options = ["--config", str(config_file)]
    key = "bb.service_tier"
    assert main(["config", "set", *options, key, "fast"]) == 0
    assert json.loads(capsys.readouterr().out) == {key: {"antes": None, "depois": "fast"}}
    assert Config.load(config_file).bb.service_tier == "fast"

    assert main(["config", "unset", *options, key]) == 0
    assert json.loads(capsys.readouterr().out) == {"antes": "fast", "depois": None}
    assert "service_tier" not in tomllib.loads(config_file.read_text())["bb"]


def test_unset_turn_minutes(config_file, capsys):
    config_file.write_text(
        config_file.read_text().replace("stale_minutes = 30", "stale_minutes = 30\nturn_minutes = 60")
    )
    assert main(["config", "unset", "--config", str(config_file), "watchdog.turn_minutes"]) == 0
    assert tomllib.loads(config_file.read_text())["watchdog"] == {"stale_minutes": 30}
    assert json.loads(capsys.readouterr().out) == {"antes": 60, "depois": None}


@pytest.mark.parametrize(
    "key,value,message",
    [
        ("approval", "x", "Configuração TOML inválida"),
        ("github.ci_fix_attempts", "-1", "Configuração TOML inválida"),
        ("watchdog.turn_minutes", "0", "watchdog.turn_minutes"),
        ("agent_login", "outro", "agent_login"),
        ("repository", "outro/repo", "repository"),
        ("bb.desconhecida", "x", "Chave desconhecida"),
    ],
)
def test_refused_set(config_file, capsys, key, value, message):
    original = config_file.read_bytes()
    files = set(config_file.parent.iterdir())
    assert main(["config", "set", "--config", str(config_file), key, value]) == 1
    assert message in capsys.readouterr().err
    assert config_file.read_bytes() == original
    assert set(config_file.parent.iterdir()) == files


@pytest.mark.parametrize("key", ["portrait.summary_failures", "portrait.triage_failures", "portrait.pending_minutes"])
def test_set_portrait_signal_limit(config_file, key):
    config_file.write_text(
        config_file.read_text() + '\n[portrait]\nprovider = "codex"\nmodel = "portrait-model"\n'
        'every_closed_tasks = 2\nmax_interval_days = 7\n'
    )
    args = ["config", "set", "--config", str(config_file), key]
    original = config_file.read_bytes()
    assert main([*args, "0"]) == 1
    assert config_file.read_bytes() == original
    assert main([*args, "8"]) == 0
    assert tomllib.loads(config_file.read_text())["portrait"][key.split(".")[1]] == 8


@pytest.mark.parametrize(
    "action,name,extra",
    [
        ("authors", "Bob", []),
        ("repositories", "Acme/Outro", ["--project", "proj_2"]),
    ],
)
def test_add_remove(config_file, capsys, action, name, extra):
    for operation in ("add", "remove"):
        args = ["config", action, operation, "--config", str(config_file)]
        options = extra if operation == "add" else []
        assert main([*args, name, *options]) == 0
        change = json.loads(capsys.readouterr().out)
        assert change["antes"] != change["depois"]
        data = tomllib.loads(config_file.read_text())
        if action == "authors":
            assert data["allowed_authors"] == (["alice", name] if operation == "add" else ["alice"])
        else:
            assert data["repositories"] == ({name: {"project": "proj_2"}} if operation == "add" else {})
        original = config_file.read_bytes()
        files = set(config_file.parent.iterdir())
        stat = config_file.stat()
        assert main([*args, name.lower(), *options]) == 0
        assert "Nada mudou" in capsys.readouterr().out
        assert config_file.read_bytes() == original
        assert (config_file.stat().st_ino, config_file.stat().st_mtime_ns) == (stat.st_ino, stat.st_mtime_ns)
        assert set(config_file.parent.iterdir()) == files
