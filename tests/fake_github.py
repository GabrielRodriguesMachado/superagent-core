import json
import sqlite3
from contextlib import closing

import httpx


class Crash(BaseException):
    pass


class FakeGitHub:
    def __init__(self, bb, database):
        self.bb = bb
        self.database = database
        self.comments = []
        self.reactions = {}
        self.prs = []
        self.calls = []
        self.failures = {}
        self.issues = {}
        self.issue_closures = {}
        self.review_threads = {}
        self.crash_after = None
        self.transport = httpx.MockTransport(self.respond)
        self.oauth_calls = []
        self.oauth_token = None
        self.oauth_login = 'Alice'

    def _pull(self, repository, number):
        url = f'https://github.com/{repository}/pull/{number}'
        return next((pr for pr in self.prs if pr['html_url'] == url), None)

    def respond(self, request):
        path = request.url.path
        if path in ('/login/oauth/access_token', '/user'):
            self.oauth_calls.append(request)
            if failure := self.failures.get((request.method, path)):
                if isinstance(failure, Exception):
                    raise failure
                return failure
            if path == '/login/oauth/access_token':
                return httpx.Response(200, json={'access_token': self.oauth_token})
            return httpx.Response(200, json={'login': self.oauth_login})
        if path == '/graphql':
            document = json.loads(request.content)
            assert request.method == 'POST' and request.headers['authorization']
            variables = document['variables']
            self.calls.append({'method': 'POST', 'suffix': path, 'body': document})
            if failure := self.failures.get(('POST', path)):
                return failure
            if document['query'].startswith('query IssueClosingState'):
                repository = f"{variables['owner']}/{variables['name']}"
                number = variables['number']
                if self._pull(repository, number) is not None:
                    conversation = {'__typename': 'PullRequest'}
                else:
                    issue = next(item for item in self.issues[repository] if item['number'] == number)
                    latest = self.issue_closures.get((repository, number))
                    conversation = {
                        '__typename': 'Issue',
                        'closed': issue['state'] == 'closed',
                        'timelineItems': {'nodes': [latest] if latest else []},
                    }
                result = {'repository': {'issueOrPullRequest': conversation}}
            elif 'number' in variables:
                threads = self.review_threads.get(variables['number'], [])
                result = {
                    'repository': {
                        'pullRequest': {
                            'reviewThreads': {
                                'nodes': threads,
                                'pageInfo': {'hasNextPage': False},
                            }
                        }
                    }
                }
            else:
                result = {'node': {'comments': self.review_threads[variables['id']][variables['after']]}}
            return httpx.Response(200, json={'data': result})
        if path in self.failures and request.method == 'GET':
            return self.failures[path]
        _, resource, owner, name, *rest = path.split('/')
        assert resource == 'repos'
        repository = f'{owner}/{name}'
        suffix = '/' + '/'.join(rest) if rest else ''
        body = json.loads(request.content) if request.content else None
        with closing(sqlite3.connect(self.database, timeout=0.1)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            states = dict(db.execute('SELECT id, state FROM effects'))
            db.rollback()
        self.calls.append(
            {
                'method': request.method,
                'repository': repository,
                'suffix': suffix,
                'body': body,
                'params': dict(request.url.params),
                'states': states,
            }
        )
        key = (request.method, suffix)
        if failure := self.failures.get((*key, request.headers.get('accept')), self.failures.get(key)):
            if isinstance(failure, Exception):
                raise failure
            return failure
        if request.method == 'GET':
            if not suffix:
                data = {'default_branch': 'main'}
            elif suffix == '/issues':
                data = self.issues.get(repository, [])
            elif suffix in ('/issues/comments', '/pulls/comments'):
                data = []
            elif suffix.startswith('/branches/'):
                commit = self.bb.state().get('remote_commit')
                return httpx.Response(200, json={'commit': {'sha': commit}}) if commit else httpx.Response(404)
            elif suffix.startswith('/pulls/') and suffix.endswith(('/reviews', '/comments')):
                data = []
            elif suffix.startswith('/pulls/'):
                pr = self._pull(repository, int(suffix.removeprefix('/pulls/'))) or {}
                data = {'state': pr.get('state', 'open'), 'merged': False, 'base': {'sha': 'b' * 40, 'ref': 'main'}}
            elif suffix.startswith('/commits/') and suffix.endswith('/check-runs'):
                data = {'total_count': 0, 'check_runs': []}
            elif suffix == '/pulls':
                assert set(request.url.params) == {'head', 'state'} and request.url.params['state'] == 'all'
                data = [
                    pr for pr in self.prs if request.url.params['head'] == owner + ':' + pr.get('head', 'bb/worker')
                ]
            elif suffix.startswith('/issues/') and suffix.endswith('/comments'):
                page = int(request.url.params.get('page', '1'))
                issue_url = str(request.url.copy_with(query=None)).removesuffix('/comments')
                comments = [item for item in self.comments if item['issue_url'] == issue_url]
                data = comments[(page - 1) * 100 : page * 100]
                headers = (
                    {
                        'Link': f'<https://api.github.com/repos/{repository}{suffix}?per_page=100&page={page + 1}>; rel="next"'
                    }
                    if len(comments) > page * 100
                    else {}
                )
                return httpx.Response(200, json=data, headers=headers)
            elif suffix.startswith('/issues/'):
                from helpers import issue

                number = int(suffix.split('/')[2])
                url = f'https://api.github.com/repos/{repository}/issues/{number}'
                data = next(
                    (item for item in self.issues.get(repository, []) if item['number'] == number),
                    issue(number=number, url=url),
                )
                pr = self._pull(repository, number)
                if pr is not None and pr.get('state') == 'closed':
                    data.update(state='closed', closed_at=pr['closed_at'], pull_request={})
            else:
                raise AssertionError(str(request.url))
            return httpx.Response(200, json=data)
        if request.method == 'PATCH':
            from helpers import CYCLE

            number = int(suffix.removeprefix('/issues/'))
            assert body == {'state': 'closed'}
            data = self._pull(repository, number)
            if data is None:
                data = next(item for item in self.issues[repository] if item['number'] == number)
                if data['state'] == 'open':
                    self.issue_closures[repository, number] = {
                        'id': f'closed-{len(self.calls)}',
                        'actor': {'login': 'robot'},
                        'closer': None,
                    }
            data.update(body, closed_at=CYCLE.isoformat())
            if self.crash_after == suffix:
                raise Crash()
            return httpx.Response(200, json=data)
        assert request.method == 'POST'
        if suffix.endswith('/reactions'):
            target = (repository, suffix)
            if target in self.reactions:
                return httpx.Response(200, json=self.reactions[target])
            data = {'id': len(self.reactions) + 1}
            self.reactions[target] = data
        elif suffix == '/issues':
            from helpers import CYCLE, issue

            number = 1000 + sum(map(len, self.issues.values()))
            data = issue(
                id=10000 + number,
                number=number,
                url=f'https://api.github.com/repos/{repository}/issues/{number}',
                html_url=f'https://github.com/{repository}/issues/{number}',
                user={'login': 'robot', 'type': 'User'},
                created_at=CYCLE.isoformat(),
                updated_at=CYCLE.isoformat(),
                **body,
            )
            self.issues.setdefault(repository, []).append(data)
        elif suffix == '/pulls':
            data = {
                'number': 12 + len(self.prs),
                'head': body['head'],
                'html_url': f'https://github.com/{repository}/pull/{12 + len(self.prs)}',
            }
            self.prs.append(data)
        elif suffix.startswith('/issues/') and suffix.endswith('/comments'):
            data = {
                'id': len(self.comments) + 1,
                'html_url': f'https://github.com/{repository}{suffix.removesuffix("/comments")}#issuecomment-{len(self.comments) + 1}',
                'issue_url': str(request.url).removesuffix('/comments'),
                'body': body['body'],
                'user': {'login': 'robot'},
            }
            self.comments.append(data)
        else:
            raise AssertionError(str(request.url))
        if self.crash_after == suffix:
            raise Crash()
        return httpx.Response(201, json=data)

    def posts(self, suffix):
        return [call for call in self.calls if call['method'] == 'POST' and call['suffix'] == suffix]
