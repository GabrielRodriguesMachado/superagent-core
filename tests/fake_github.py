import json
import sqlite3

import httpx


class Crash(BaseException):
    pass


class FakeGitHub:
    def __init__(self, bb, database):
        self.bb = bb
        self.database = database
        self.comments = []
        self.prs = []
        self.calls = []
        self.failures = {}
        self.crash_after = None
        self.transport = httpx.MockTransport(self.respond)

    def respond(self, request):
        path = request.url.path
        suffix = path.removeprefix('/repos/owner/project')
        body = json.loads(request.content) if request.content else None
        with sqlite3.connect(self.database, timeout=0.1) as db:
            db.execute('BEGIN IMMEDIATE')
            states = dict(db.execute('SELECT id, state FROM effects'))
            db.rollback()
        self.calls.append({'method': request.method, 'suffix': suffix, 'body': body,
                           'params': dict(request.url.params), 'states': states})
        key = (request.method, suffix)
        if failure := self.failures.get(key):
            if isinstance(failure, Exception):
                raise failure
            return failure
        if request.method == 'GET':
            if not suffix:
                data = {'default_branch': 'main'}
            elif suffix.startswith('/branches/'):
                commit = self.bb.state().get('remote_commit')
                return httpx.Response(200, json={'commit': {'sha': commit}}) if commit else httpx.Response(404)
            elif suffix == '/pulls':
                assert dict(request.url.params) == {'head': 'owner:bb/worker', 'state': 'all'}
                data = self.prs
            elif suffix == '/issues/7/comments':
                page = int(request.url.params.get('page', '1'))
                data = self.comments[(page - 1) * 100:page * 100]
                headers = {'Link': f'<https://api.github.com/repos/owner/project/issues/7/comments?per_page=100&page={page + 1}>; rel="next"'} if len(self.comments) > page * 100 else {}
                return httpx.Response(200, json=data, headers=headers)
            else:
                raise AssertionError(str(request.url))
            return httpx.Response(200, json=data)
        assert request.method == 'POST'
        if suffix == '/pulls':
            data = {'number': 12 + len(self.prs), 'html_url': f'https://github.com/owner/project/pull/{12 + len(self.prs)}'}
            self.prs.append(data)
        elif suffix == '/issues/7/comments':
            data = {'id': len(self.comments) + 1, 'html_url': 'https://github.com/owner/project/issues/7#issuecomment-1',
                    'body': body['body'], 'user': {'login': 'robot'}}
            self.comments.append(data)
        else:
            raise AssertionError(str(request.url))
        if self.crash_after == suffix:
            raise Crash()
        return httpx.Response(201, json=data)

    def posts(self, suffix):
        return [call for call in self.calls if call['method'] == 'POST' and call['suffix'] == suffix]
