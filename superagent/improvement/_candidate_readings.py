from sqlite3 import Row
from typing import ClassVar

from ..common import ReadRequest, ReadType, SuperagentError, json_result
from ._changes import mark_checked
from ._investigation import prompt as investigation_prompt
from ._portrait import prompt as portrait_prompt
from ._portrait_recording import record_candidates
from ._portrait_validation import validate


class _CandidateReading(ReadType):
    prompt: ClassVar["staticmethod[[Row], str]"]
    invalid_result: ClassVar[str]

    def dispatch_options(self, config):
        return config.portrait, (
            "AND (read_threads.type NOT IN ('portrait', 'investigation') OR ?)",
            config.portrait is not None,
        )

    def prepare(self, db, reading, config, api, *, settings, payload, target, pr):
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

    def collect_result(self, db, reading, final):
        try:
            result = validate(json_result(final, only_block=True), reading)
        except (ValueError, RecursionError):
            return True, None, self.invalid_result
        return result is not None, result, None

    def on_finish(self, db, reading, config, result, error):
        if not error:
            record_candidates(db, reading, result, config)


class PortraitReading(_CandidateReading):
    prompt = staticmethod(portrait_prompt)
    invalid_result = 'Resultado do retrato inválido.'

    def on_finish(self, db, reading, config, result, error):
        if not error:
            mark_checked(db, reading['effect_id'], result.get('verdicts', []))
            record_candidates(db, reading, result, config)


class InvestigationReading(_CandidateReading):
    prompt = staticmethod(investigation_prompt)
    invalid_result = 'Resultado da investigação inválido.'
