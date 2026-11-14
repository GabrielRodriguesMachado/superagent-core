import hashlib
import hmac
import json
import sqlite3
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

from .store import connect

BODY_LIMIT = 5_000_000


class WebhookServer(HTTPServer):
    def __init__(self, port, database, repository, secret, wake):
        self.database = database
        self.repository = repository.casefold()
        self.secret = secret.encode()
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

    def respond(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler despacha métodos desconhecidos por este caminho.
        self.respond((404 if self.path != "/github" else 405) if code == 501 else code)

    def do_POST(self):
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
            if not isinstance(repository, str) or repository.casefold() != self.server.repository:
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
                        (delivery_id, event_type, self.server.repository, content, datetime.now(UTC).isoformat()),
                    )
            finally:
                db.close()
        except sqlite3.Error:
            self.respond(500)
            return
        self.server.wake.set()
        self.respond(202)
