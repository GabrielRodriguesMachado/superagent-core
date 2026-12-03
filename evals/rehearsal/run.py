import argparse
import json
import os
import re
from pathlib import Path

from superagent.adapters import github_api_client

from ._github import POLL_SECONDS, Failure, GitHub

TOKEN_ENV = 'SUPERAGENT_REHEARSAL_TOKEN'


def capture_error(body, minimum):
    lines = [line for line in body.splitlines() if line.strip()]
    if any(line.startswith('Legendas ignoradas') for line in lines):
        return 'O comentário contém Legendas ignoradas.'
    images = [index for index, line in enumerate(lines) if re.fullmatch(r'!\[Captura \d+\]\(.+\)', line)]
    if len(images) < minimum:
        return f'Capturas insuficientes: {len(images)} de {minimum}.'
    for position, index in enumerate(images, 1):
        caption_line = lines[index + 1] if index + 1 < len(lines) else ''
        caption = re.fullmatch(r'`[^`]+` — (`+) (.+) \1', caption_line)
        if not caption or not caption[2].strip():
            return f'Imagem sem legenda: captura {position}.'
    return ''


def comment_order(item):
    return item['created_at'], item.get('id') or 0


def number(item):
    value = item.get('number')
    if type(value) is not int or value < 1:
        raise Failure('GitHub retornou um número inválido.')
    return value


class Rehearsal:
    def __init__(self, api, args, token):
        self.api, self.args, self.token = api, args, token
        self.report = {'repository': self.safe(args.repository), 'issue': None, 'pr': None, 'plan': None, 'steps': []}
        self.issue = self.pr = self.sha = self.latest = self.started = None
        self.observed = ''

    def safe(self, value):
        return value.replace(self.token, '[OCULTO]') if self.token else value

    def steps(self):
        return (
            ('Abrir issue', self.create),
            ('Esperar plano', self.plan),
            ('Aprovar plano', self.approve),
            ('Esperar PR', self.pull_request),
            ('Esperar entrega', lambda: self.wait(lambda: self.comment(self.issue, 'Entrega da revisão'))),
            ('Conferir capturas', self.captures if self.args.expect_captures is not None else None),
            ('Esperar revisão', self.review),
            ('Conferir checks', self.checks),
            ('Fazer merge e esperar fechamento', self.merge if self.args.merge else None),
        )

    def wait(self, read):
        while not (result := read()):
            self.api.wait(POLL_SECONDS)
        return result

    def authored(self, item, since):
        return ((item.get('user') or {}).get('login') or '').casefold() == self.args.agent.casefold() and (
            item.get('created_at') or ''
        ) >= since

    def comment(self, conversation, prefix='', match=lambda body: True):
        items = self.api.pages(f'/issues/{number(conversation)}/comments')
        authored = (item for item in items if self.authored(item, conversation['created_at']) and item.get('body'))
        comments = sorted(authored, key=comment_order, reverse=True)
        if comments and (self.latest is None or comment_order(comments[0]) >= comment_order(self.latest)):
            self.latest = comments[0]
        bodies = (item['body'] for item in comments)
        return next((body for body in bodies if body.startswith(prefix) and match(body)), None)

    def create(self):
        if not re.fullmatch(r'[\w-]+/[\w.-]+', self.args.repository) or self.args.repository.endswith(('/.', '/..')):
            raise Failure('Informe --repository como DONO/NOME.')
        header, _, body = self.args.issue_file.read_text(encoding='utf-8').partition('\n')
        title = header.removeprefix('Título: ').strip()
        if not header.startswith('Título: ') or not title:
            raise Failure('A primeira linha deve começar com Título: e conter o título.')
        self.issue = self.api.request('POST', '/issues', {'title': title, 'body': body}).json()
        self.report['issue'], self.started = number(self.issue), self.api.clock()
        if not self.issue.get('created_at'):
            raise Failure('GitHub não informou a data de criação da issue.')
        return f"Issue #{self.report['issue']}."

    def plan(self):
        body = self.wait(lambda: self.comment(self.issue, 'Plano — revisão '))
        self.report['plan'] = self.safe(body)
        return body.splitlines()[0]

    def approve(self):
        self.api.request('POST', f'/issues/{number(self.issue)}/comments', {'body': '/aprovar'})
        return 'Comentário /aprovar enviado.'

    def pull_request(self):
        repository = self.api.get('')
        base = repository.get('default_branch')
        if not base:
            raise Failure('GitHub não informou a branch padrão.')
        closing = f'Closes #{number(self.issue)}'

        def find():
            self.comment(self.issue)
            for pr in self.api.pages('/pulls', state='all', base=base, sort='created', direction='desc'):
                if (pr.get('body') or '').splitlines()[:1] == [closing] and self.authored(pr, self.issue['created_at']):
                    return pr
            return None

        allowed = (method for method in ('squash', 'merge', 'rebase') if repository.get(f'allow_{method}_merge'))
        self.method = next(allowed, None)
        self.pr = self.wait(find)
        self.report['pr'] = number(self.pr)
        return f"PR #{self.report['pr']}."

    def captures(self):
        def find():
            if body := self.comment(self.pr, 'Capturas enviadas pelo worker.'):
                self.observed = capture_error(body, self.args.expect_captures)
                return not self.observed
            return False

        self.wait(find)
        return 'Capturas e legendas conferidas.'

    def head(self):
        value = (self.api.get(f'/pulls/{number(self.pr)}').get('head') or {}).get('sha') or ''
        if not re.fullmatch(r'[0-9a-f]{40}', value):
            raise Failure('GitHub não informou um SHA válido para a ponta do PR.')
        return value

    def review(self):
        def find():
            self.sha = self.head()
            commit = f'Commit revisado: {self.sha}'
            body = self.comment(
                self.pr, match=lambda text: 'Revisão automática' in text and commit in text.splitlines()
            )
            if body:
                lines = body.splitlines()
                if 'Veredito: changes' in lines:
                    raise Failure('Veredito: changes.')
                if 'Veredito: approve' in lines:
                    return f'Veredito: approve no SHA {self.sha}.'
            return None

        return self.wait(find)

    def checks(self):
        def find():
            checks = list(self.api.pages(f'/commits/{self.sha}/check-runs', key='check_runs'))
            finished = [check for check in checks if check.get('status') == 'completed' and check.get('conclusion')]
            for check in finished:
                if check['conclusion'] != 'success':
                    raise Failure(f"Check {check.get('name') or 'sem nome'}: {check['conclusion']}.")
            if self.head() != self.sha:
                raise Failure('A ponta do PR mudou depois da revisão.')
            if checks and len(finished) == len(checks):
                return f'{len(checks)} checks concluídos com sucesso.'
            return None

        return self.wait(find)

    def merge(self):
        path = f'/pulls/{number(self.pr)}/merge'
        options = {'merge_method': self.method} if self.method else {}
        response = self.api.request('PUT', path, {'sha': self.sha, **options}).json()
        if response.get('merged') is not True:
            raise Failure('GitHub não confirmou o merge.')
        self.wait(lambda: self.api.get(f'/issues/{number(self.issue)}').get('state') == 'closed')
        return 'Merge confirmado e issue fechada.'

    def run(self):
        failed = False
        for name, action in self.steps():
            status, detail, elapsed = 'NÃO EXECUTADO', 'Falha anterior.' if failed else 'Opção omitida.', None
            if action and not failed:
                try:
                    if not self.token:
                        raise Failure(f'Defina {TOKEN_ENV}.')
                    detail = action()
                    self.api.remaining()
                    status = 'PASSOU'
                except (Failure, ValueError, TypeError, AttributeError, OSError, KeyError) as error:
                    status, failed = 'FALHOU', True
                    detail = str(error) if isinstance(error, Failure) else 'Arquivo ou resposta do GitHub inválida.'
                    parts = [detail, self.observed]
                    if self.latest:
                        parts.append('Último comentário: ' + ' '.join(self.safe(self.latest['body']).split())[:160])
                    detail = ' '.join(filter(None, parts))
                elapsed = round(self.api.clock() - self.started, 2) if self.started is not None else None
            detail = ' '.join(self.safe(detail).split())[:350]
            self.report['steps'].append({'name': name, 'result': status, 'seconds': elapsed, 'detail': detail})
            print(f"{status} {name} ({str(elapsed) + ' s' if elapsed is not None else '—'}) {detail}")
        return int(failed)


def main(argv=None, *, transport=None, **clock_options):
    parser = argparse.ArgumentParser()
    for option in ('repository', 'agent'):
        parser.add_argument(f'--{option}', required=True)
    for option in ('issue-file', 'output'):
        parser.add_argument(f'--{option}', required=True, type=Path)
    parser.add_argument('--timeout-minutes', type=int, default=15)
    parser.add_argument('--expect-captures', type=int)
    parser.add_argument('--merge', action='store_true')
    args = parser.parse_args(argv)
    if args.timeout_minutes <= 0 or (args.expect_captures is not None and args.expect_captures < 0):
        parser.error('Informe prazo positivo e quantidade de capturas não negativa.')
    token = os.environ.get(TOKEN_ENV, '')
    try:
        args.output.mkdir(parents=True, exist_ok=True)
        with (args.output / 'report.json').open('x', encoding='utf-8') as report:
            with github_api_client(token, transport=transport) as client:
                api = GitHub(client, args.repository, args.timeout_minutes * 60, **clock_options)
                rehearsal = Rehearsal(api, args, token)
                status = rehearsal.run()
                json.dump(rehearsal.report, report, ensure_ascii=False, indent=2)
                return status
    except OSError:
        print('FALHOU Relatório (—) Use um diretório de saída gravável e sem report.json.')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
