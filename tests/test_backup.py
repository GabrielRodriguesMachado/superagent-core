import os
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from helpers import CYCLE, issue

import superagent.common._backup as backup
import superagent.common._schema as schema
from superagent.common._config import SuperagentError
from superagent.dispatch._cycle import dispatch


@pytest.mark.parametrize('journal_mode', ['delete', 'wal'])
def test_copy_preserves_rows_and_passes_integrity_check(
    config, database, run_cycle, tmp_path, monkeypatch, journal_mode
):
    run_cycle([issue()])
    dispatch(config, database)
    directory = tmp_path / 'nested' / 'backups'
    original_connect = sqlite3.connect
    connections = []

    def connect(path, **kwargs):
        connections.append((path, kwargs))
        return original_connect(path, **kwargs)

    with closing(original_connect(database)) as source:
        source.execute(f'PRAGMA journal_mode = {journal_mode}')
        with source:
            source.execute("UPDATE tasks SET pending_command = 'persistido na cópia'")
        expected = {
            table: source.execute(f'SELECT * FROM {table} ORDER BY id').fetchall() for table in ('tasks', 'effects')
        }
        assert all(expected.values())
        monkeypatch.setattr(backup.sqlite3, 'connect', connect)
        result = backup.backup(database, directory, 86400, 7, clock=lambda: CYCLE)
    assert connections[0] == (f'{database.as_uri()}?mode=ro', {'uri': True})
    path = directory / result['file']
    assert path.name == f'state-20260102T000000Z-v{schema.SCHEMA_VERSION}.sqlite3'
    assert result == {'file': path.name, 'size': path.stat().st_size, 'schema_version': schema.SCHEMA_VERSION}
    assert list(directory.iterdir()) == [path]
    with closing(original_connect(path)) as copied:
        assert copied.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
        assert copied.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        for table, rows in expected.items():
            assert copied.execute(f'SELECT * FROM {table} ORDER BY id').fetchall() == rows


@pytest.mark.parametrize(
    'before_migration, version, elapsed, expected_connections',
    [
        (False, schema.SCHEMA_VERSION, 59, 0),
        (False, schema.SCHEMA_VERSION - 1, 59, 0),
        (True, schema.SCHEMA_VERSION - 1, 59, 2),
        (True, schema.SCHEMA_VERSION, 59, 1),
        (False, schema.SCHEMA_VERSION, 60, 2),
    ],
)
def test_recent_copy_avoids_connection_unless_before_migration(
    database, tmp_path, monkeypatch, before_migration, version, elapsed, expected_connections
):
    with closing(sqlite3.connect(database)) as source:
        source.execute(f'PRAGMA user_version = {version}')
    directory = tmp_path / 'backups'
    first = backup.backup(database, directory, 60, 7, clock=lambda: CYCLE)
    previous = directory / first['file']
    previous_bytes = previous.read_bytes()
    original_connect = sqlite3.connect
    connections = []

    def connect(path, **kwargs):
        connections.append(path)
        return original_connect(path, **kwargs)

    monkeypatch.setattr(backup.sqlite3, 'connect', connect)
    result = backup.backup(
        database,
        directory,
        60,
        7,
        before_migration=before_migration,
        clock=lambda: CYCLE + timedelta(seconds=elapsed),
    )
    assert len(connections) == expected_connections
    assert previous.read_bytes() == previous_bytes
    if expected_connections == 2:
        assert result is not None
        assert result['schema_version'] == version
        assert set(directory.iterdir()) == {previous, directory / result['file']}
        assert len(list(directory.iterdir())) == 2
    else:
        assert result is None
        assert list(directory.iterdir()) == [previous]


@pytest.mark.parametrize('elapsed, expected_count', [(59, 1), (60, 2), (61, 2)])
def test_interval_uses_filename_time(database, tmp_path, elapsed, expected_count):
    directory = tmp_path / 'backups'
    first = backup.backup(database, directory, 60, 7, clock=lambda: CYCLE)
    path = directory / first['file']
    os.utime(path, (CYCLE.timestamp() + 3600, CYCLE.timestamp() + 3600))
    result = backup.backup(database, directory, 60, 7, clock=lambda: CYCLE + timedelta(seconds=elapsed))
    assert len(list(directory.iterdir())) == expected_count
    assert (result is None) == (expected_count == 1)


def test_rotation_keeps_newest_matching_files(database, tmp_path):
    directory = tmp_path / 'backups'
    directory.mkdir()
    others = ['notes.txt', 'state-20261399T000000Z-v29.sqlite3', 'state-20250101T000000Z-v29.sqlite3.extra']
    for name in others:
        (directory / name).write_text('preservar')
    foreign_directory = directory / 'state-20250101T000000Z-v29.sqlite3'
    foreign_directory.mkdir()
    copies = []
    for elapsed in range(3):
        result = backup.backup(database, directory, 1, 2, clock=lambda: CYCLE + timedelta(seconds=elapsed))
        copies.append(directory / result['file'])
        assert sum(path.exists() for path in copies) == min(elapsed + 1, 2)
    assert not copies[0].exists()
    assert all(path.exists() for path in copies[1:])
    assert all((directory / name).read_text() == 'preservar' for name in others)
    assert foreign_directory.is_dir()


@pytest.mark.parametrize('failure', ['backup', 'integrity', 'rename'])
def test_failed_copy_removes_temporary_and_preserves_previous(database, tmp_path, monkeypatch, failure):
    directory = tmp_path / 'backups'
    previous = backup.backup(database, directory, 60, 1, clock=lambda: CYCLE)
    previous_path = directory / previous['file']
    previous_bytes = previous_path.read_bytes()
    original_connect = sqlite3.connect
    seen_temporary = []

    class Connection(sqlite3.Connection):
        def backup(self, destination):
            if failure == 'backup':
                raise sqlite3.OperationalError('falha simulada na cópia')
            return super().backup(destination)

        def execute(self, statement, *args):
            if failure == 'integrity' and statement == 'PRAGMA integrity_check':
                return super().execute("SELECT 'corrompido'")
            return super().execute(statement, *args)

    def connect(path, **kwargs):
        if isinstance(path, Path):
            assert path.parent == directory and path.exists()
            seen_temporary.append(path)
        return original_connect(path, factory=Connection, **kwargs)

    def replace(path, target):
        raise PermissionError('falha simulada na renomeação')

    with monkeypatch.context() as patch:
        patch.setattr(backup.sqlite3, 'connect', connect)
        if failure == 'rename':
            patch.setattr(Path, 'replace', replace)
        with pytest.raises((SuperagentError, sqlite3.Error, PermissionError)):
            backup.backup(database, directory, 60, 1, clock=lambda: CYCLE + timedelta(seconds=60))
    assert len(seen_temporary) == 1
    assert not seen_temporary[0].exists()
    assert list(directory.iterdir()) == [previous_path]
    assert previous_path.read_bytes() == previous_bytes
    result = backup.backup(database, directory, 60, 1, clock=lambda: CYCLE + timedelta(seconds=61))
    assert result is not None
    assert list(directory.iterdir()) == [directory / result['file']]


def test_missing_database_does_not_create_backup_directory(tmp_path):
    directory = tmp_path / 'backups'
    database = tmp_path / 'missing.sqlite3'
    assert backup.backup(database, directory, 60, 7, before_migration=True) is None
    assert not database.exists()
    assert not directory.exists()
