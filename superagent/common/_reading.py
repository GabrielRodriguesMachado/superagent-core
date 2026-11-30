from abc import ABC, abstractmethod
from dataclasses import dataclass

from ._config import NotesConfig, PortraitConfig, ReviewConfig

FOLLOW_UP_REVIEW_PREFIX = 'read:review:follow-up:spawn:'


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
    def dispatch_options(
        self, config
    ) -> tuple[NotesConfig | PortraitConfig | ReviewConfig | None, tuple[str, bool] | None]:
        """Devolve a seção de configuração e um filtro SQL opcional com seu parâmetro."""

    def preflight(self, db, reading, api, clock, section):
        return section is not None, None

    @abstractmethod
    def prepare(self, db, reading, config, api, *, settings, payload, target, pr) -> ReadRequest | str:
        """Devolve o pedido ou o erro que deve encerrar a leitura."""

    def on_claim(self, db, reading, prepared):
        return None

    def redact_send_error(self, failure, prepared):
        return None

    @abstractmethod
    def collect_result(self, db, reading, final) -> tuple[bool, dict | str | None, str | None]:
        """Devolve (concluir, resultado, erro). Um resultado nulo pode concluir a leitura."""

    @abstractmethod
    def on_finish(self, db, reading, config, result, error):
        """Grava os efeitos do tipo dentro da transação de encerramento."""
