import re
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict

from ._config import SuperagentError
from ._schema import SCHEMA_VERSION

BACKUP_NAME = re.compile(r"state-(\d{8}T\d{6}Z)-v\d+\.sqlite3")


class _BackupResult(TypedDict):
    file: str
    size: int
    schema_version: int


def backup(
    database: Path,
    directory: Path,
    interval: int,
    keep: int,
    *,
    before_migration: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> _BackupResult | None:
    temporary = None
    try:
        if not database.exists():
            return None
        now = clock().astimezone(UTC)
        directory.mkdir(parents=True, exist_ok=True)
        copies: list[tuple[datetime, Path]] = []
        for path in directory.iterdir():
            match = BACKUP_NAME.fullmatch(path.name)
            if match and path.is_file():
                try:
                    created = datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
                except ValueError:
                    continue
                copies.append((created, path))
        copies.sort(reverse=True)
        recent = bool(copies) and (now - copies[0][0]).total_seconds() < interval
        if recent and not before_migration:
            return None
        with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as source:
            version: int = source.execute("PRAGMA user_version").fetchone()[0]
            if recent and version >= SCHEMA_VERSION:
                return None
            with tempfile.NamedTemporaryFile(dir=directory, prefix=".backup-", suffix=".tmp", delete=False) as file:
                temporary = Path(file.name)
            with closing(sqlite3.connect(temporary)) as destination:
                source.backup(destination)
                if destination.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise SuperagentError("A cópia não passou no integrity_check.")
                version = destination.execute("PRAGMA user_version").fetchone()[0]
            final = directory / f"state-{now:%Y%m%dT%H%M%SZ}-v{version}.sqlite3"
            temporary.replace(final)
        copies = [(created, path) for created, path in copies if path != final]
        copies.append((now, final))
        for _, path in sorted(copies, reverse=True)[keep:]:
            path.unlink()
        return {"file": final.name, "size": final.stat().st_size, "schema_version": version}
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
