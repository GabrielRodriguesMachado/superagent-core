from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection, Row
from typing import Any, Protocol, Self

from ._config import BBConfig, Config, NotesConfig, PortraitConfig, ReviewConfig, SuperagentError

FOLLOW_UP_REVIEW_PREFIX = 'read:review:follow-up:spawn:'

type _Section = NotesConfig | PortraitConfig | ReviewConfig | None
type ReadingRow = Row | Mapping[str, Any]
type _Result = dict[str, Any] | str | None
type ReadPR = dict[str, Any]


class _ReadAPI(Protocol):
    def local_pr(self: Self, number: int) -> tuple[ReadPR | None, str | None]: ...
    def default_branch(self: Self) -> str: ...
    def review_diff(self: Self, pr: ReadPR) -> tuple[dict[str, str], str]: ...
    def request(self: Self, method: str, suffix: str) -> tuple[Any, Mapping[str, Mapping[str, str]]]: ...
    def comparison_patch(self: Self, base: str, head: str) -> str | None: ...


@dataclass(kw_only=True)
class ReadRequest:
    text: str
    title: str
    head: str | None
    base: str
    base_branch: str | None
    target: str | None
    environment: str | None = None
    write_token: str | None = None


class ReadType(ABC):
    @abstractmethod
    def dispatch_options(self: Self, config: Config) -> tuple[_Section, tuple[str, bool] | None]:
        """Devolve a seção de configuração e um filtro SQL opcional com seu parâmetro."""

    def preflight(
        self: Self, db: Connection, reading: ReadingRow, api: _ReadAPI, clock: Callable[[], datetime], section: _Section
    ) -> tuple[bool, ReadPR | None]:
        return section is not None, None

    @abstractmethod
    def prepare(
        self: Self,
        db: Connection,
        reading: ReadingRow,
        config: Config,
        api: _ReadAPI,
        *,
        settings: BBConfig,
        payload: dict[str, Any],
        target: str | None,
        pr: ReadPR | None,
    ) -> ReadRequest | str:
        """Devolve o pedido ou o erro que deve encerrar a leitura."""

    def on_claim(self: Self, db: Connection, reading: ReadingRow, prepared: ReadRequest) -> None:
        return None

    def redact_send_error(self: Self, failure: SuperagentError, prepared: ReadRequest) -> None:
        return None

    @abstractmethod
    def collect_result(
        self: Self, db: Connection, reading: ReadingRow, final: str | None
    ) -> tuple[bool, _Result, str | None]:
        """Devolve (concluir, resultado, erro). Um resultado nulo pode concluir a leitura."""

    @abstractmethod
    def on_finish(
        self: Self, db: Connection, reading: ReadingRow, config: Config, result: _Result, error: str | None
    ) -> None:
        """Grava os efeitos do tipo dentro da transação de encerramento."""
