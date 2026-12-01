from collections.abc import Sequence
from email.message import Message
from io import BufferedIOBase
from pathlib import Path
from threading import Event
from typing import Protocol

from ..common import Config


class PageServer(Protocol):
    database: Path
    oauth_client_id: str
    oauth_client_secret: str
    wake: Event


class PageHandler(Protocol):
    server: PageServer
    config: Config
    command: str
    path: str
    headers: Message
    rfile: BufferedIOBase

    def respond(self, status: int, *, headers: Sequence[tuple[str, str]] = (), body: bytes = b'') -> None: ...

    def respond_json(self, status: int, data: object = None) -> None: ...
