import hashlib
import secrets
from typing import cast

from ..common import ReadRequest, ReadType, SuperagentError
from . import _notes as notes


class NotesReading(ReadType):
    def dispatch_options(self, config):
        return config.notes, ("AND (read_threads.type != 'notes' OR ?)", config.notes is not None)

    def prepare(self, db, reading, config, api, *, settings, payload, target, pr):
        base = 'origin/' + api.default_branch()
        try:
            write_token = secrets.token_urlsafe(32)
            request = notes.prompt(db, reading, write_token)
        except SuperagentError as failure:
            return str(failure)
        return ReadRequest(
            text=request,
            title=f"Notes · {reading['effect_id']}",
            head=reading['commit_sha'],
            base=base,
            base_branch=base,
            target=target,
            write_token=write_token,
        )

    def on_claim(self, db, reading, prepared):
        db.execute(
            "UPDATE memory_requests SET state = 'running' WHERE effect_id = ?",
            (reading['effect_id'],),
        )
        write_token = cast(str, prepared.write_token)
        db.execute(
            'UPDATE read_threads SET write_token_hash = ? WHERE effect_id = ?',
            (hashlib.sha256(write_token.encode()).hexdigest(), reading['effect_id']),
        )

    def redact_send_error(self, failure, prepared):
        failure.args = (str(failure).replace(cast(str, prepared.write_token), '[credencial omitida]'),)

    def collect_result(self, db, reading, final):
        result = (
            final[:2000] if final is not None and notes.memory_request(db, reading['effect_id']) is not None else None
        )
        return True, result, None

    def on_finish(self, db, reading, config, result, error):
        db.execute(
            '''UPDATE memory_requests SET state = ?, result = ?, error = ? WHERE effect_id = ?''',
            ('failed' if error else 'done', result, error[:200] if error else None, reading['effect_id']),
        )
