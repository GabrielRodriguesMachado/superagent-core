import hashlib
import hmac
import json
import mimetypes
import os
import re
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import socket
from threading import Event, Thread
from typing import Any, NoReturn, cast
from urllib.parse import parse_qs, unquote, urlsplit

from ..common import Config, connect, issue_title
from ..memory import issue_record, memory_index, notes, subject_detail
from ..page import PageHandler, auth
from ..page import handle as handle_page
from ..page import write as write_page
from ..tasks import search_tasks, task_documents

BODY_LIMIT = 5_000_000
BB_BODY_LIMIT = 1_000


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(value)


def _bb_notice(body: bytes) -> tuple[bool, str | None]:
    try:
        payload = json.loads(body, parse_constant=_reject_json_constant)
        data = cast(dict[str, object], payload) if isinstance(payload, dict) else {}
        if data.get("event") == "heartbeat":
            return True, None
        thread_id = data.get("thread_id")
        if not isinstance(thread_id, str) or not 1 <= len(thread_id) <= 200:
            return False, None
        thread_id.encode("utf-8")
    except (ValueError, RecursionError):
        return False, None
    return False, thread_id


class WebhookServer(ThreadingHTTPServer):
    def __init__(self, port: int, database: Path, config: Config, secret: str, wake: Event) -> None:
        self.database = database
        self.config = config
        self.secret = secret.encode()
        self.bb_secret = os.environ.get('SUPERAGENT_BB_SECRET', '').encode()
        self.memory_token = os.environ.get('SUPERAGENT_MEMORY_READ_TOKEN', '')
        self.oauth_client_id = os.environ.get('SUPERAGENT_OAUTH_CLIENT_ID', '')
        self.oauth_client_secret = os.environ.get('SUPERAGENT_OAUTH_CLIENT_SECRET', '')
        self.web_dir = os.environ.get('SUPERAGENT_WEB_DIR', '')
        self.wake = wake
        db = connect(database)
        db.close()
        super().__init__(("", port), WebhookHandler)

    def get_request(self) -> tuple[socket, Any]:
        connection, address = super().get_request()
        connection.settimeout(30)
        return connection, address

    def start(self) -> Thread:
        thread = Thread(target=self.serve_forever, daemon=True)
        thread.start()
        return thread


class WebhookHandler(BaseHTTPRequestHandler):
    def parse_request(self) -> bool:
        self.config = cast(WebhookServer, self.server).config
        return super().parse_request()

    def log_message(self, format: str, *args: object) -> None:
        pass

    def respond(self, status: int, *, headers: Sequence[tuple[str, str]] = (), body: bytes = b'') -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.respond((404 if self.path != "/github" else 405) if code == 501 else code)

    def respond_json(self, status: int, data: object = None) -> None:
        body = json.dumps(
            data if data is not None else {'error': self.responses[status][0]}, ensure_ascii=False
        ).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.startswith('/app/'):
            self.serve_web()
            return
        if self.path.startswith('/api/') and urlsplit(self.path).path != '/api/me':
            handle_page(cast(PageHandler, self))
            return
        if self.path.startswith(('/auth/', '/api/')):
            auth.handle(cast(PageHandler, self))
            return
        if not self.path.startswith('/memory/'):
            self.respond(405 if self.path == '/github' else 404)
            return
        url = urlsplit(self.path)
        path = unquote(url.path)
        subject = re.fullmatch(r'/memory/subjects/([a-z0-9-]+)', path)
        record = re.fullmatch(r'/memory/records/([^/]+)/([^/]+)/([1-9][0-9]*)', path)
        server = cast(WebhookServer, self.server)
        if not server.memory_token or not (path in ('/memory/index', '/memory/search') or subject or record):
            self.respond_json(404)
            return
        if not hmac.compare_digest(
            self.headers.get('Authorization', '').encode(), ('Bearer ' + server.memory_token).encode()
        ):
            self.respond_json(401)
            return
        repositories = self.config.repository_names
        title_authors = issue_title.authors(self.config)
        with closing(sqlite3.connect(Path(server.database).resolve().as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            if path == '/memory/index':
                data = memory_index(db, repositories)
            elif subject:
                data = subject_detail(db, repositories, subject[1], metadata=False, title_authors=title_authors)
            elif record:
                repository = (record[1] + '/' + record[2]).casefold()
                data = (
                    issue_record(db, repository, record[3], title_authors=title_authors)
                    if repository in repositories
                    else None
                )
            else:
                query = parse_qs(url.query).get('q', [''])[0]
                documents = [
                    document | {'repository': repository}
                    for repository in repositories
                    for document in task_documents(db, repository, title_authors=title_authors)
                ]
                data = [
                    {key: item[key] for key in ('repository', 'title', 'state', 'closed_reason', 'pr_number')}
                    | {'issue': item['number']}
                    for item in search_tasks(documents, query, 5)
                ]
        self.respond_json(404 if data is None else 200, data)

    def serve_web(self) -> None:
        server = cast(WebhookServer, self.server)
        if not server.web_dir:
            self.respond(404)
            return
        path = unquote(urlsplit(self.path).path).removeprefix('/app/')
        try:
            root = Path(server.web_dir).resolve()
            file = (root / (path or 'index.html')).resolve()
            if '..' in Path(path).parts or not file.is_relative_to(root):
                self.respond(404)
                return
            body = file.read_bytes()
        except (OSError, ValueError):
            self.respond(404)
            return
        content_type = mimetypes.guess_type(file.name)[0] or 'application/octet-stream'
        self.respond(200, headers=(('Content-Type', content_type),), body=body)

    def do_PUT(self) -> None:
        self.write_memory()

    def do_DELETE(self) -> None:
        self.write_memory()

    def write_memory(self) -> None:
        if self.path.startswith('/api/'):
            write_page(cast(PageHandler, self))
            return
        if not self.path.startswith('/memory/'):
            self.respond(405 if self.path == '/github' else 404)
            return
        path = unquote(urlsplit(self.path).path)
        subject = re.fullmatch(r'/memory/subjects/([^/]+)/([^/]+)/([^/]+)', path)
        record = re.fullmatch(r'/memory/records/([^/]+)/([^/]+)/([1-9][0-9]*)', path)
        server = cast(WebhookServer, self.server)
        if not server.memory_token or not (subject or record and self.command == 'PUT'):
            self.respond_json(404)
            return
        authorization = self.headers.get('Authorization', '')
        if not authorization.startswith('Bearer '):
            self.respond_json(403)
            return
        token_hash = hashlib.sha256(authorization.removeprefix('Bearer ').encode()).hexdigest()
        try:
            with closing(connect(server.database)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                reading = db.execute(
                    """SELECT * FROM read_threads WHERE type = 'notes' AND state = 'running'
                       AND repository IN (SELECT value FROM json_each(?)) AND write_token_hash = ?""",
                    (json.dumps(self.config.repository_names), token_hash),
                ).fetchone()
                if reading is None:
                    self.respond_json(403)
                    return
                data = None
                if self.command == 'PUT':
                    try:
                        length = int(self.headers.get('Content-Length', ''))
                        if not 0 <= length <= BODY_LIMIT or self.headers.get('Transfer-Encoding'):
                            raise ValueError
                        body = self.rfile.read(length)
                        if len(body) != length:
                            raise ValueError
                        data = json.loads(body)
                    except (ValueError, RecursionError):
                        raise ValueError('Corpo JSON inválido.') from None
                if record:
                    repository = (record[1] + '/' + record[2]).casefold()
                    notes.write_record(db, reading, repository, int(record[3]), data)
                else:
                    subject = cast(re.Match[str], subject)
                    repository = (subject[1] + '/' + subject[2]).casefold()
                    notes.write_subject(db, reading, repository, subject[3], data, remove=self.command == 'DELETE')
        except ValueError as error:
            self.respond_json(422, {'error': str(error)})
            return
        except sqlite3.Error:
            self.respond_json(500)
            return
        self.respond_json(200, {'ok': True})

    def _read_signed_body(self, signature_header: str, secret: bytes, limit: int) -> tuple[bytes, int] | None:
        signature = self.headers.get(signature_header, "")
        if not signature.startswith("sha256="):
            self.respond(401)
            return None
        try:
            length = int(self.headers.get("Content-Length", ""))
            if length < 0 or self.headers.get("Transfer-Encoding"):
                raise ValueError
        except ValueError:
            self.respond(400)
            return None
        if length > limit:
            self.respond(413)
            return None
        body = self.rfile.read(length)
        expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            self.respond(401)
            return None
        return body, length

    def _handle_bb_notice(self, server: WebhookServer) -> None:
        signed = self._read_signed_body("X-Superagent-Signature-256", server.bb_secret, BB_BODY_LIMIT)
        if signed is None:
            return
        received_at = datetime.now(UTC)
        heartbeat, thread_id = _bb_notice(signed[0])
        status = 202
        try:
            with closing(connect(server.database)) as db, db:
                stamp = received_at.isoformat()
                db.execute(
                    """INSERT INTO bb_plugin_health (id, received_at) VALUES (1, ?)
                       ON CONFLICT(id) DO UPDATE SET received_at = excluded.received_at,
                           recovered_at = CASE WHEN notice_key IS NOT NULL THEN COALESCE(recovered_at, excluded.received_at) END
                       WHERE excluded.received_at > bb_plugin_health.received_at""",
                    (stamp,),
                )
                if thread_id is not None:
                    db.execute(
                        """INSERT INTO thread_notices (thread_id, received_at) VALUES (?, ?)
                           ON CONFLICT(thread_id) DO UPDATE SET received_at = excluded.received_at
                           WHERE excluded.received_at > thread_notices.received_at""",
                        (thread_id, stamp),
                    )
                    db.execute(
                        "DELETE FROM thread_notices WHERE received_at < ?",
                        ((received_at - timedelta(hours=1)).isoformat(),),
                    )
        except sqlite3.Error:
            status = 500
        if not heartbeat:
            server.wake.set()
        self.respond(status)

    def do_POST(self) -> None:
        if self.path.startswith('/api/'):
            write_page(cast(PageHandler, self))
            return
        if self.path.startswith('/auth/'):
            auth.handle(cast(PageHandler, self))
            return
        server = cast(WebhookServer, self.server)
        if self.path == "/bb" and server.bb_secret:
            self._handle_bb_notice(server)
            return
        if self.path != "/github":
            self.respond(404)
            return
        signed = self._read_signed_body("X-Hub-Signature-256", server.secret, BODY_LIMIT)
        if signed is None:
            return
        body, length = signed
        try:
            content = body.decode("utf-8")
            payload = json.loads(content)
            repository = payload["repository"]["full_name"]
            if not isinstance(repository, str) or repository.casefold() not in self.config.repository_names:
                self.respond(422)
                return
        except (ValueError, KeyError, TypeError, RecursionError):
            self.respond(422)
            return
        delivery_id = self.headers.get("X-GitHub-Delivery")
        event_type = self.headers.get("X-GitHub-Event")
        if not delivery_id or not event_type or len(body) != length:
            self.respond(400)
            return
        try:
            db = connect(server.database)
            try:
                with db:
                    db.execute(
                        """INSERT INTO webhook_deliveries
                                  (delivery_id, event_type, repository, payload, received_at)
                                  VALUES (?, ?, ?, ?, ?) ON CONFLICT(delivery_id) DO NOTHING""",
                        (delivery_id, event_type, repository.casefold(), content, datetime.now(UTC).isoformat()),
                    )
            finally:
                db.close()
        except sqlite3.Error:
            self.respond(500)
            return
        server.wake.set()
        self.respond(202)
