import json
from sqlite3 import Connection
from typing import ClassVar, Protocol, cast

from ..common import (
    BBConfig,
    Config,
    JSONObject,
    PortraitConfig,
    ReadingRow,
    ReadPR,
    ReadRequest,
    ReadType,
    SuperagentError,
    json_result,
)
from ._changes import mark_checked
from ._investigation import prompt as investigation_prompt
from ._portrait import RULES as PORTRAIT_RULES
from ._portrait import prompt as portrait_prompt
from ._portrait_recording import record_candidates
from ._portrait_validation import validate


class _DefaultBranchAPI(Protocol):
    def default_branch(self) -> str: ...


class _CandidateReading(ReadType):
    prompt: ClassVar["staticmethod[[ReadingRow], str]"]
    invalid_result: ClassVar[str]

    def dispatch_options(self, config: Config) -> tuple[PortraitConfig | None, tuple[str, bool]]:
        return config.portrait, (
            "AND (read_threads.type NOT IN ('portrait', 'investigation') OR ?)",
            config.portrait is not None,
        )

    def prepare(
        self,
        db: Connection,
        reading: ReadingRow,
        config: Config,
        api: _DefaultBranchAPI,
        *,
        settings: BBConfig,
        payload: JSONObject,
        target: str | None,
        pr: ReadPR | None,
    ) -> ReadRequest | str:
        base = 'origin/' + api.default_branch()
        try:
            request = self.prompt(reading)
        except SuperagentError as failure:
            return str(failure)
        return ReadRequest(
            text=request,
            title=f"{reading['type'].title()} · {reading['effect_id']}",
            head=reading['commit_sha'],
            base=base,
            base_branch=base,
            target=target,
        )

    def collect_result(
        self, db: Connection, reading: ReadingRow, final: str | None
    ) -> tuple[bool, JSONObject | str | None, str | None]:
        try:
            result = validate(json_result(final, only_block=True), reading)
        except (ValueError, RecursionError):
            return True, None, self.invalid_result
        return True, result, None

    def on_finish(
        self, db: Connection, reading: ReadingRow, config: Config, result: JSONObject | str | None, error: str | None
    ) -> None:
        if not error:
            record_candidates(db, reading, cast(JSONObject, result), config)


class PortraitReading(_CandidateReading):
    prompt = staticmethod(portrait_prompt)
    invalid_result = 'Resultado do retrato inválido.'

    def on_claim(self, db: Connection, reading: ReadingRow, prepared: ReadRequest) -> None:
        data = json.loads(reading['request_data'])
        reserved_changes = data.get('changes')
        if not reserved_changes:
            return
        sent_changes = json.loads(prepared.text.removeprefix(PORTRAIT_RULES))['changes']
        if sent_changes != reserved_changes:
            db.execute(
                'UPDATE read_threads SET request_data = ? WHERE effect_id = ?',
                (json.dumps(data | {'changes': sent_changes}, ensure_ascii=False), reading['effect_id']),
            )

    def on_finish(
        self, db: Connection, reading: ReadingRow, config: Config, result: JSONObject | str | None, error: str | None
    ) -> None:
        if not error:
            checked = cast(JSONObject, result)
            mark_checked(db, reading['effect_id'], checked.get('verdicts', []))
            record_candidates(db, reading, checked, config)


class InvestigationReading(_CandidateReading):
    prompt = staticmethod(investigation_prompt)
    invalid_result = 'Resultado da investigação inválido.'
