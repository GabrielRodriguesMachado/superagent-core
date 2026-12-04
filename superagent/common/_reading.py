from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection, Row
from typing import Any, Protocol

from ._config import BBConfig, Config, NotesConfig, PortraitConfig, ReviewConfig, SuperagentError
from ._text import JSONValue

FOLLOW_UP_REVIEW_PREFIX = 'read:review:follow-up:spawn:'

type ReadSection = NotesConfig | PortraitConfig | ReviewConfig | None
type ReadingRow = Row | Mapping[str, Any]
type _Result = dict[str, Any] | str | None
type ReadPR = dict[str, Any]


class ReadAPI(Protocol):
    def local_pr(self, number: int) -> tuple[ReadPR | None, str | None]: ...
    def default_branch(self) -> str: ...
    def review_diff(self, pr: ReadPR) -> tuple[dict[str, str], str]: ...
    def request(self, method: str, suffix: str) -> tuple[Any, Mapping[str | None, Mapping[str, str]]]: ...
    def comparison_patch(self, base: str, head: str) -> str | None: ...
    def check_runs(self, commit: str, *, completed_name: str | None = None) -> list[JSONValue]: ...


@dataclass(kw_only=True)
class ReadRequest:
    text: str
    title: str
    head: str | None
    base: str
    base_branch: str
    target: str | None
    environment: str | None = None
    write_token: str | None = None


class ReadType(ABC):
    @abstractmethod
    def dispatch_options(self, config: Config) -> tuple[ReadSection, tuple[str, bool] | None]:
        """Devolve a seção de configuração e um filtro SQL opcional com seu parâmetro."""

    def preflight(
        self, db: Connection, reading: ReadingRow, api: ReadAPI, clock: Callable[[], datetime], section: ReadSection
    ) -> tuple[bool, ReadPR | None]:
        return section is not None, None

    @abstractmethod
    def prepare(
        self,
        db: Connection,
        reading: ReadingRow,
        config: Config,
        api: ReadAPI,
        *,
        settings: BBConfig,
        payload: dict[str, Any],
        target: str | None,
        pr: ReadPR | None,
    ) -> ReadRequest | str:
        """Devolve o pedido ou o erro que deve encerrar a leitura."""

    def on_claim(self, db: Connection, reading: ReadingRow, prepared: ReadRequest) -> None:
        return None

    def redact_send_error(self, failure: SuperagentError, prepared: ReadRequest) -> None:
        return None

    @abstractmethod
    def collect_result(
        self, db: Connection, reading: ReadingRow, final: str | None
    ) -> tuple[bool, _Result, str | None]:
        """Devolve (concluir, resultado, erro). Um resultado nulo pode concluir a leitura."""

    @abstractmethod
    def on_finish(
        self, db: Connection, reading: ReadingRow, config: Config, result: _Result, error: str | None
    ) -> None:
        """Grava os efeitos do tipo dentro da transação de encerramento."""
