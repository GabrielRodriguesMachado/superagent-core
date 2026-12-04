import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Protocol

from ._config import SuperagentError
from ._schema import (
    MIGRATION_V2,
    MIGRATION_V3,
    MIGRATION_V4,
    MIGRATION_V5,
    MIGRATION_V6,
    MIGRATION_V7,
    MIGRATION_V8,
    MIGRATION_V9,
    MIGRATION_V10,
    MIGRATION_V11,
    MIGRATION_V12,
    MIGRATION_V13,
    MIGRATION_V14,
    MIGRATION_V15,
    MIGRATION_V16,
    MIGRATION_V17,
    MIGRATION_V18,
    MIGRATION_V19,
    MIGRATION_V20,
    MIGRATION_V21,
    MIGRATION_V22,
    MIGRATION_V23,
    MIGRATION_V24,
    MIGRATION_V25,
    MIGRATION_V26,
    MIGRATION_V27,
    MIGRATION_V28,
    MIGRATION_V29,
    MIGRATION_V30,
    MIGRATION_V31,
    MIGRATION_V32,
    MIGRATION_V33,
    MIGRATION_V34,
    MIGRATION_V35,
    MIGRATION_V36,
    MIGRATION_V37,
    MIGRATION_V38,
    MIGRATION_V39,
    MIGRATION_V40,
    MIGRATION_V41,
    MIGRATION_V42,
    MIGRATION_V43,
    MIGRATION_V44,
    MIGRATION_V45,
    MIGRATION_V46,
    MIGRATION_V47,
    MIGRATION_V48,
    MIGRATION_V49,
    MIGRATION_V50,
    MIGRATION_V51,
    MIGRATION_V52,
    MIGRATION_V53,
    MIGRATION_V54,
    MIGRATION_V55,
    MIGRATION_V56,
    MIGRATION_V57,
    MIGRATION_V58,
    MIGRATION_V59,
    MIGRATION_V60,
    MIGRATION_V61,
    MIGRATION_V62,
    MIGRATION_V63,
    MIGRATION_V64,
    MIGRATION_V65,
    MIGRATION_V66,
    SCHEMA_V1,
    SCHEMA_VERSION,
)


def connect(path: Path) -> sqlite3.Connection:  # noqa: C901, PLR0915 - migrações em ordem; exceção permanente
    db = sqlite3.connect(path)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.executescript(SCHEMA_V1)
            version = 1
        if version == 1:
            db.executescript(MIGRATION_V2)
            version = 2
        if version == 2:
            db.executescript(MIGRATION_V3)
            version = 3
        if version == 3:
            db.executescript(MIGRATION_V4)
            version = 4
        if version == 4:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V5)
            db.execute("PRAGMA foreign_keys = ON")
            version = 5
        if version == 5:
            db.executescript(MIGRATION_V6)
            version = 6
        if version == 6:
            db.executescript(MIGRATION_V7)
            version = 7
        if version == 7:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V8)
            db.execute("PRAGMA foreign_keys = ON")
            version = 8
        if version == 8:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V9)
            db.execute("PRAGMA foreign_keys = ON")
            version = 9
        if version == 9:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V10)
            db.execute("PRAGMA foreign_keys = ON")
            version = 10
        if version == 10:
            db.executescript(MIGRATION_V11)
            version = 11
        if version == 11:
            db.executescript(MIGRATION_V12)
            version = 12
        if version == 12:
            db.executescript(MIGRATION_V13)
            version = 13
        if version == 13:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V14)
            db.execute("PRAGMA foreign_keys = ON")
            version = 14
        if version == 14:
            db.executescript(MIGRATION_V15)
            version = 15
        if version == 15:
            db.executescript(MIGRATION_V16)
            version = 16
        if version == 16:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V17)
            db.execute("PRAGMA foreign_keys = ON")
            version = 17
        if version == 17:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V18)
            db.execute("PRAGMA foreign_keys = ON")
            version = 18
        if version == 18:
            db.executescript(MIGRATION_V19)
            version = 19
        if version == 19:
            db.executescript(MIGRATION_V20)
            version = 20
        if version == 20:
            db.executescript(MIGRATION_V21)
            version = 21
        if version == 21:
            db.executescript(MIGRATION_V22)
            version = 22
        if version == 22:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V23)
            db.execute("PRAGMA foreign_keys = ON")
            version = 23
        if version == 23:
            db.executescript(MIGRATION_V24)
            version = 24
        if version == 24:
            db.executescript(MIGRATION_V25)
            version = 25
        if version == 25:
            db.executescript(MIGRATION_V26)
            version = 26
        if version == 26:
            db.executescript(MIGRATION_V27)
            version = 27
        if version == 27:
            db.executescript(MIGRATION_V28)
            version = 28
        if version == 28:
            db.executescript(MIGRATION_V29)
            version = 29
        if version == 29:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V30)
            db.execute("PRAGMA foreign_keys = ON")
            version = 30
        if version == 30:
            db.executescript(MIGRATION_V31)
            version = 31
        if version == 31:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V32)
            db.execute("PRAGMA foreign_keys = ON")
            version = 32
        if version == 32:
            db.executescript(MIGRATION_V33)
            version = 33
        if version == 33:
            db.executescript(MIGRATION_V34)
            version = 34
        if version == 34:
            db.executescript(MIGRATION_V35)
            version = 35
        if version == 35:
            db.executescript(MIGRATION_V36)
            version = 36
        if version == 36:
            db.executescript(MIGRATION_V37)
            version = 37
        if version == 37:
            db.executescript(MIGRATION_V38)
            version = 38
        if version == 38:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V39)
            db.execute("PRAGMA foreign_keys = ON")
            version = 39
        if version == 39:
            db.executescript(MIGRATION_V40)
            version = 40
        if version == 40:
            db.executescript(MIGRATION_V41)
            version = 41
        if version == 41:
            db.executescript(MIGRATION_V42)
            version = 42
        if version == 42:
            db.executescript(MIGRATION_V43)
            version = 43
        if version == 43:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V44)
            db.execute("PRAGMA foreign_keys = ON")
            version = 44
        if version == 44:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V45)
            db.execute("PRAGMA foreign_keys = ON")
            version = 45
        if version == 45:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V46)
            db.execute("PRAGMA foreign_keys = ON")
            version = 46
        if version == 46:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V47)
            db.execute("PRAGMA foreign_keys = ON")
            version = 47
        if version == 47:
            db.executescript(MIGRATION_V48)
            version = 48
        if version == 48:
            db.executescript(MIGRATION_V49)
            version = 49
        if version == 49:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V50)
            db.execute("PRAGMA foreign_keys = ON")
            version = 50
        if version == 50:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V51)
            db.execute("PRAGMA foreign_keys = ON")
            version = 51
        if version == 51:
            db.executescript(MIGRATION_V52)
            version = 52
        if version == 52:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V53)
            db.execute("PRAGMA foreign_keys = ON")
            version = 53
        if version == 53:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V54)
            db.execute("PRAGMA foreign_keys = ON")
            version = 54
        if version == 54:
            db.executescript(MIGRATION_V55)
            version = 55
        if version == 55:
            db.executescript(MIGRATION_V56)
            version = 56
        if version == 56:
            db.executescript(MIGRATION_V57)
            version = 57
        if version == 57:
            db.executescript(MIGRATION_V58)
            version = 58
        if version == 58:
            db.executescript(MIGRATION_V59)
            version = 59
        if version == 59:
            db.executescript(MIGRATION_V60)
            version = 60
        if version == 60:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V61)
            db.execute("PRAGMA foreign_keys = ON")
            version = 61
        if version == 61:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V62)
            db.execute("PRAGMA foreign_keys = ON")
            version = 62
        if version == 62:
            db.executescript(MIGRATION_V63)
            version = 63
        if version == 63:
            db.executescript(MIGRATION_V64)
            version = 64
        if version == 64:
            db.executescript(MIGRATION_V65)
            version = 65
        if version == 65:
            db.executescript(MIGRATION_V66)
        elif version != SCHEMA_VERSION:
            raise SuperagentError("Versão do banco não suportada.")
        return db
    except Exception:
        db.close()
        raise


class _Event(Protocol):
    @property
    def kind(self) -> str: ...

    @property
    def channel(self) -> str: ...

    @property
    def author(self) -> str: ...

    @property
    def conversation_url(self) -> str: ...

    @property
    def repository(self) -> str: ...

    @property
    def number(self) -> int | None: ...

    @property
    def is_pull_request(self) -> bool | None: ...

    @property
    def identity(self) -> str: ...

    @property
    def external_id(self) -> int: ...

    @property
    def title(self) -> str: ...

    @property
    def body(self) -> str: ...

    @property
    def created_at(self) -> str: ...

    @property
    def path(self) -> str | None: ...

    @property
    def line(self) -> int | None: ...


type _RowData = dict[str, Any]


def save_event(
    db: sqlite3.Connection, event: _Event, decision: str, reason: str | None, task_id: str | None = None
) -> int:
    if event.kind != 'page_message' and (event.kind == 'page_request') != (event.channel == 'page'):
        raise ValueError('Evento incompatível com o canal da conversa.')
    if event.kind in ('page_request', 'page_message') and not re.fullmatch(r'[A-Za-z0-9-]+', event.author):
        raise ValueError('Evento da página exige login de pessoa.')
    conversation = db.execute(
        """
        INSERT INTO conversations (url, repository, number, is_pull_request, channel) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET is_pull_request = COALESCE(excluded.is_pull_request, conversations.is_pull_request)
        WHERE conversations.channel = excluded.channel
        RETURNING channel
    """,
        (event.conversation_url, event.repository, event.number, event.is_pull_request, event.channel),
    ).fetchone()
    if conversation is None:
        raise ValueError('Evento incompatível com o canal da conversa.')
    return db.execute(
        """
        INSERT INTO triggers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(identity) DO NOTHING
    """,
        (
            event.identity,
            event.kind,
            event.external_id,
            event.conversation_url,
            event.author,
            event.title,
            event.body,
            event.created_at,
            decision,
            reason,
            task_id,
            event.path,
            event.line,
        ),
    ).rowcount


def list_deliveries(path: Path, state: str | None = None) -> list[_RowData]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        query = "SELECT delivery_id, event_type, received_at, state, error FROM webhook_deliveries"
        params: tuple[str, ...] = ()
        if state:
            query += " WHERE state = ?"
            params = (state,)
        return [dict(row) for row in db.execute(query + " ORDER BY sequence", params)]
    finally:
        db.close()


def list_triggers(path: Path, decision: str | None = None) -> list[_RowData]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        query = "SELECT * FROM triggers"
        params: tuple[str, ...] = ()
        if decision:
            query += " WHERE decision = ?"
            params = (decision,)
        return [dict(row) for row in db.execute(query + " ORDER BY rowid", params)]
    finally:
        db.close()


def list_tasks(path: Path, *, include_issue: bool = False) -> list[_RowData]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        tasks: list[_RowData] = [
            dict(row)
            for row in db.execute("""
            SELECT tasks.*, effects.id AS effect_id, effects.state AS effect_state,
                   effects.machine, effects.receipt, effects.error, conversations.repository
            FROM tasks JOIN effects ON effects.task_id = tasks.id AND effects.kind = 'spawn'
            JOIN conversations ON conversations.url = tasks.conversation_url
            ORDER BY tasks.created_at, tasks.rowid
        """)
        ]
        for task in tasks:
            if include_issue:
                task.update(
                    db.execute(
                        """SELECT conversations.number,
                            (SELECT title FROM triggers WHERE conversation_url = ? AND kind IN ('issue', 'page_request')
                             ORDER BY rowid DESC LIMIT 1) AS title
                           FROM conversations WHERE conversations.url = ?""",
                        (task["conversation_url"], task["conversation_url"]),
                    ).fetchone()
                )
            task["stalled_reasons"] = [
                dict(row)
                for row in db.execute(
                    """SELECT reason, first_seen_at FROM watchdog_occurrences
                   WHERE task_id = ? AND closed_at IS NULL ORDER BY id""",
                    (task["id"],),
                )
            ]
            task["pending_file_changes"] = [
                {"interaction_id": row["interaction_id"], "subject": json.loads(row["subject"]), "error": row["error"]}
                for row in db.execute(
                    """SELECT interaction_id, subject, error FROM file_change_approvals
                                         WHERE task_id = ? AND pending = 1 ORDER BY rowid""",
                    (task["id"],),
                )
            ]
        return tasks
    finally:
        db.close()


def list_plans(path: Path) -> list[_RowData]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in db.execute("""
            SELECT * FROM plan_revisions AS plan
            WHERE revision = (SELECT MAX(revision) FROM plan_revisions WHERE task_id = plan.task_id)
            ORDER BY rowid
        """)
        ]
    finally:
        db.close()


def list_effects(path: Path, task_id: str) -> list[_RowData]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in db.execute("SELECT * FROM effects WHERE task_id = ? ORDER BY created_at, rowid", (task_id,))
        ]
    finally:
        db.close()
