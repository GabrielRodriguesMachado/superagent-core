import hashlib
import hmac
import json
import mimetypes
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, unquote, urlsplit

from . import auth, notes
from .page import handle as handle_page
from .recall import current_subjects, issue_record, search_tasks, task_documents
from .store import connect

BODY_LIMIT = 5_000_000


class WebhookServer(ThreadingHTTPServer):
    def __init__(self, port, database, repositories, secret, wake, allowed_authors=()):
        self.database = database
        self.repositories = tuple(name.casefold() for name in repositories)
        self.secret = secret.encode()
        self.memory_token = os.environ.get('SUPERAGENT_MEMORY_READ_TOKEN', '')
        self.oauth_client_id = os.environ.get('SUPERAGENT_OAUTH_CLIENT_ID', '')
        self.oauth_client_secret = os.environ.get('SUPERAGENT_OAUTH_CLIENT_SECRET', '')
        self.web_dir = os.environ.get('SUPERAGENT_WEB_DIR', '')
        self.allowed_authors = allowed_authors
        self.wake = wake
        db = connect(database)
        db.close()
        super().__init__(("", port), WebhookHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(30)
        return connection, address

    def start(self):
        thread = Thread(target=self.serve_forever, daemon=True)
        thread.start()
        return thread


class WebhookHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def respond(self, status, *, headers=(), body=b''):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler despacha métodos desconhecidos por este caminho.
        self.respond((404 if self.path != "/github" else 405) if code == 501 else code)

    def respond_json(self, status, data=None):
        body = json.dumps(
            data if data is not None else {'error': self.responses[status][0]}, ensure_ascii=False
        ).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith('/app/'):
            self.serve_web()
            return
        if self.path.startswith('/api/') and urlsplit(self.path).path != '/api/me':
            handle_page(self)
            return
        if self.path.startswith(('/auth/', '/api/')):
            auth.handle(self)
            return
        if not self.path.startswith('/memory/'):
            self.respond(405 if self.path == '/github' else 404)
            return
        url = urlsplit(self.path)
        path = unquote(url.path)
        subject = re.fullmatch(r'/memory/subjects/([a-z0-9-]+)', path)
        record = re.fullmatch(r'/memory/records/([^/]+)/([^/]+)/([1-9][0-9]*)', path)
        if not self.server.memory_token or not (path in ('/memory/index', '/memory/search') or subject or record):
            self.respond_json(404)
            return
        if not hmac.compare_digest(
            self.headers.get('Authorization', '').encode(), ('Bearer ' + self.server.memory_token).encode()
        ):
            self.respond_json(401)
            return
        repositories = self.server.repositories
        with closing(sqlite3.connect(Path(self.server.database).resolve().as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            if path == '/memory/index':
                data = [
                    {key: page[key] for key in ('slug', 'repository', 'title', 'description')}
                    | {'records': len(page['issues'])}
                    for page in current_subjects(db, repositories)
                ]
            elif subject:
                parts = []
                for page in current_subjects(db, repositories):
                    if page['slug'] != subject[1]:
                        continue
                    part = {key: page[key] for key in ('repository', 'slug', 'title', 'description', 'state', 'issues')}
                    part['records'] = [
                        {key: item[key] for key in ('repository', 'issue', 'title')}
                        for issue in page['issues']
                        if issue.split('#')[0] in repositories
                        and (item := issue_record(db, *issue.split('#'))) is not None
                    ]
                    parts.append(part)
                data = parts or None
            elif record:
                repository = (record[1] + '/' + record[2]).casefold()
                data = issue_record(db, repository, record[3]) if repository in repositories else None
            else:
                query = parse_qs(url.query).get('q', [''])[0]
                documents = [
                    document | {'repository': repository}
                    for repository in repositories
                    for document in task_documents(db, repository)
                ]
                data = [
                    {key: item[key] for key in ('repository', 'title', 'state', 'closed_reason', 'pr_number')}
                    | {'issue': item['number']}
                    for item in search_tasks(documents, query, 5)
                ]
        self.respond_json(404 if data is None else 200, data)

    def serve_web(self):
        if not self.server.web_dir:
            self.respond(404)
            return
        path = unquote(urlsplit(self.path).path).removeprefix('/app/')
        try:
            root = Path(self.server.web_dir).resolve()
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

    def do_PUT(self):
        self.write_memory()

    def do_DELETE(self):
        self.write_memory()

    def write_memory(self):
        if not self.path.startswith('/memory/'):
            self.respond(405 if self.path == '/github' else 404)
            return
        path = unquote(urlsplit(self.path).path)
        subject = re.fullmatch(r'/memory/subjects/([^/]+)/([^/]+)/([^/]+)', path)
        record = re.fullmatch(r'/memory/records/([^/]+)/([^/]+)/([1-9][0-9]*)', path)
        if not self.server.memory_token or not (subject or record and self.command == 'PUT'):
            self.respond_json(404)
            return
        authorization = self.headers.get('Authorization', '')
        if not authorization.startswith('Bearer '):
            self.respond_json(403)
            return
        token_hash = hashlib.sha256(authorization.removeprefix('Bearer ').encode()).hexdigest()
        try:
            with closing(connect(self.server.database)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                reading = db.execute(
                    """SELECT * FROM read_threads WHERE type = 'notes' AND state = 'running'
                       AND repository IN (SELECT value FROM json_each(?)) AND write_token_hash = ?""",
                    (json.dumps(self.server.repositories), token_hash),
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
                    repository = (subject[1] + '/' + subject[2]).casefold()
                    notes.write_subject(db, reading, repository, subject[3], data, remove=self.command == 'DELETE')
        except ValueError as error:
            self.respond_json(422, {'error': str(error)})
            return
        except sqlite3.Error:
            self.respond_json(500)
            return
        self.respond_json(200, {'ok': True})

    def do_POST(self):
        if self.path.startswith(('/auth/', '/api/')):
            auth.handle(self)
            return
        if self.path != "/github":
            self.respond(404)
            return
        signature = self.headers.get("X-Hub-Signature-256", "")
        if not signature.startswith("sha256="):
            self.respond(401)
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
            if length < 0 or self.headers.get("Transfer-Encoding"):
                raise ValueError
        except ValueError:
            self.respond(400)
            return
        if length > BODY_LIMIT:
            self.respond(413)
            return
        body = self.rfile.read(length)
        expected = "sha256=" + hmac.new(self.server.secret, body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            self.respond(401)
            return
        try:
            content = body.decode("utf-8")
            payload = json.loads(content)
            repository = payload["repository"]["full_name"]
            if not isinstance(repository, str) or repository.casefold() not in self.server.repositories:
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
            db = connect(self.server.database)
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
        self.server.wake.set()
        self.respond(202)
