import json
import sqlite3

import httpx


class FakeLinear:
    def __init__(self, database):
        self.database = database
        self.calls = []
        self.description = 'Descrição do card.'
        self.title = 'Exportar tarefas'
        self.failures = {}
        self.identifiers = {}

    def respond(self, request):
        assert str(request.url) == 'https://api.linear.app/graphql'
        assert request.method == 'POST'
        data = json.loads(request.content)
        identifier = data['variables']['id']
        with sqlite3.connect(self.database, timeout=0.1) as db:
            db.execute('BEGIN IMMEDIATE')
            assert db.execute('SELECT 1 FROM linear_cards WHERE identifier = ?', (identifier,)).fetchone()
            db.rollback()
        self.calls.append(request)
        failure = self.failures.get(identifier)
        if isinstance(failure, BaseException):
            raise failure
        if failure is not None:
            return httpx.Response(failure, json={'data': {'issue': None}}, request=request)
        identifier = self.identifiers.get(identifier, identifier)
        return httpx.Response(
            200,
            json={
                'data': {
                    'issue': {
                        'identifier': identifier,
                        'title': self.title,
                        'description': self.description,
                        'url': f'https://linear.app/equipe/issue/{identifier}/exportar',
                        'state': {'name': 'Todo'},
                        'labels': {'nodes': [{'name': 'core'}]},
                    }
                }
            },
            request=request,
        )
