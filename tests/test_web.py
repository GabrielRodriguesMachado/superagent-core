from contextlib import closing
from http.client import HTTPConnection
from threading import Event

from superagent.intake._webhook import WebhookServer


def test_serve_front(database, config, tmp_path, monkeypatch):
    root = tmp_path / 'web'
    (root / 'assets').mkdir(parents=True)
    (root / 'index.html').write_text('<h1>Superagent</h1>')
    (root / 'assets/style.css').write_text('body { margin: 0; }')
    (tmp_path / 'outside.txt').write_text('outside')
    (root / 'outside.txt').symlink_to(tmp_path / 'outside.txt')
    monkeypatch.delenv('SUPERAGENT_OAUTH_CLIENT_ID', raising=False)
    monkeypatch.delenv('SUPERAGENT_OAUTH_CLIENT_SECRET', raising=False)
    for configured in (True, False):
        if configured:
            monkeypatch.setenv('SUPERAGENT_WEB_DIR', str(root))
        else:
            monkeypatch.delenv('SUPERAGENT_WEB_DIR', raising=False)
        server = WebhookServer(0, database, config, 'test-secret', Event())
        thread = server.start()
        try:
            with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as connection:
                connection.request('GET', '/app/')
                response = connection.getresponse()
                assert response.status == (200 if configured else 404)
                assert response.read() == (b'<h1>Superagent</h1>' if configured else b'')
                if configured:
                    assert response.getheader('Content-Type') == 'text/html'
                    connection.request('GET', '/app/assets/style.css')
                    response = connection.getresponse()
                    assert response.status == 200
                    assert response.getheader('Content-Type') == 'text/css'
                    assert response.read() == b'body { margin: 0; }'
                    for path in (
                        '/app/../outside.txt',
                        '/app/%2e%2e/outside.txt',
                        '/app/assets/../index.html',
                        '/app/outside.txt',
                    ):
                        connection.request('GET', path)
                        response = connection.getresponse()
                        assert response.status == 404
                        assert response.read() == b''
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
