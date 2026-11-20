import argparse
import json
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from superagent import bb
from superagent.config import BBConfig
from superagent.watchdog import redact

TURN_TIMEOUT = 120


class Mismatch(Exception):
    pass


def checked(condition, observed):
    if not condition:
        raise Mismatch(observed)
    return observed


def wait_for(description, read):
    deadline = monotonic() + TURN_TIMEOUT
    while (remaining := deadline - monotonic()) > 0:
        if result := read():
            return result
        sleep(min(1, remaining))
    raise Mismatch(f'Prazo esgotado ao aguardar {description}.')


def error_detail(error):
    return redact(f'{type(error).__name__}: {error}')


def output_text(value):
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='replace')
    return redact(value) if value is not None else None


def run(output, version, contracts, cleanup):
    output.mkdir(parents=True, exist_ok=True)
    report = {'bb_version': version, 'date': datetime.now(UTC).isoformat(), 'contracts': []}
    with (output / 'report.json').open('x', encoding='utf-8') as summary:
        try:
            for name, expected, check in contracts:
                with (output / f'{name}.jsonl').open('x', encoding='utf-8') as evidence:

                    def record(args, exit_code, stdout, stderr, file=evidence):
                        row = {
                            'args': [redact(arg) for arg in args[1:]],
                            'exit_code': exit_code,
                            'stdout': output_text(stdout),
                            'stderr': output_text(stderr),
                        }
                        file.write(json.dumps(row, ensure_ascii=False) + '\n')

                    try:
                        with bb.observe_calls(record):
                            observed = check()
                        passed = True
                    except Mismatch as error:
                        observed, passed = error.args[0], False
                    except Exception as error:
                        observed, passed = error_detail(error), False
                report['contracts'].append({'name': name, 'expected': expected, 'observed': observed, 'passed': passed})
                print(f'{"PASSOU" if passed else "FALHOU"} {name}: {json.dumps(observed, ensure_ascii=False)}')
        finally:
            try:
                report['cleanup_errors'] = cleanup()
            except Exception as error:
                report['cleanup_errors'] = [error_detail(error)]
            json.dump(report, summary, ensure_ascii=False, indent=2)
            summary.write('\n')
    return int(bool(report['cleanup_errors']) or any(not row['passed'] for row in report['contracts']))


class Rehearsal:
    def __init__(self, settings):
        self.settings = settings
        self.spawned = {}
        self.thread_id = None
        self.cleanup_attempted = set()
        self.archive_attempted = set()
        self.cleanup_errors = []

    def contracts(self):
        return (
            ('base-valida', 'Worktree em origin/<branch padrão> com id, branchName e path.', self.valid_base),
            ('base-inexistente', 'O BB rejeita um SHA ausente do clone e informa a causa.', self.missing_base),
            ('terminal', 'Saída, código de erro, argumento com espaço e diretório sob plugins/.', self.terminal),
            ('turno', 'Pedido, início, conclusão com status, resposta final e marcador.', self.turn),
            ('mensagem-em-turno', 'queue espera outro turno e auto entra no turno ativo.', self.active_message),
            ('tokens', 'Seis números inteiros após o turno.', self.tokens),
            ('plano', 'Plano legível pelo caminho de captura do núcleo.', self.plan),
            ('limpeza', 'A pasta existe antes da limpeza e desaparece depois.', self.storage),
            ('arquivamento', 'Duas chamadas aceitas, archivedAt preenchido e log preservado.', self.archive),
        )

    def thread(self):
        return checked(self.thread_id is not None, self.thread_id or 'Thread da base válida indisponível.')

    @staticmethod
    def environment_id(shown):
        env = shown.get('environment')
        env_id = env.get('id') if isinstance(env, dict) else None
        if not isinstance(env_id, str) or not env_id:
            raise Mismatch('Ambiente da thread sem id.')
        return env_id

    def spawn(self, base):
        title = f'Ensaio BB · {uuid4()}'
        self.spawned[title] = None
        thread_id = bb.spawn(
            self.settings,
            self.settings.machine,
            title,
            'Responda apenas BB_OK.',
            base_branch=base,
            permission_mode='accept-edits',
            plan=False,
        )
        self.spawned[title] = thread_id
        return thread_id

    def valid_base(self):
        machines = [
            machine.get('id')
            for machine in bb.machines()
            if self.settings.machine in (machine.get('id'), machine['name'])
        ]
        checked(len(machines) == 1 and isinstance(machines[0], str) and machines[0], 'Máquina BB não identificada.')
        branches = bb.call(['project', 'branches', self.settings.project, '--host', machines[0], '--limit', '1'])
        base = branches.get('originDefaultBranch') if isinstance(branches, dict) else None
        checked(
            isinstance(base, str) and base.startswith('origin/') and len(base) > len('origin/'),
            'O BB não retornou a branch padrão de origin.',
        )
        self.thread_id = self.spawn(base)
        env = bb.thread_environment(self.thread_id, require_idle=False)
        return {
            'base': base,
            'thread_id': self.thread_id,
            **{key: redact(env[key]) for key in ('id', 'branchName', 'path')},
        }

    def missing_base(self):
        sha = uuid4().hex + uuid4().hex[:8]
        try:
            thread_id = self.spawn(sha)
        except bb.BBError as error:
            message = str(error)
            missing = re.search(
                r'invalid reference|unknown revision|not a valid object name|needed a single revision|'
                r'could not (?:find|resolve).*\b(?:base|ref|revision|commit)\b|'
                r'\b(?:base|ref|revision|commit)\b.*(?:not found|does not exist)',
                message,
                re.IGNORECASE,
            )
            return checked(missing is not None, {'base': sha, 'message': redact(message)})
        raise Mismatch({'base': sha, 'thread_id': thread_id})

    @staticmethod
    def cwd(environment):
        cwd = bb.terminal(environment, ['pwd', '-P'])
        base, _, suffix = cwd.rpartition('/plugins/')
        checked(base.startswith('/') and bool(suffix), redact(cwd))
        return cwd

    def terminal(self):
        env = self.environment_id(bb.show_thread(self.thread()))
        output = bb.terminal(env, ['printf', '%s\\n', 'BB com espaço'])
        result = bb.call(
            [
                'terminal',
                'run',
                '--environment',
                env,
                '--timeout',
                '10s',
                '--',
                'sh',
                '-c',
                'printf "BB_ERRO\\n"; exit 23',
            ]
        )
        result = result if isinstance(result, dict) else {}
        failed_output = result.get('output')
        observed = {
            'cwd': redact(self.cwd(env)),
            'success_output': redact(output),
            'failure_status': result.get('status'),
            'failure_exit_code': result.get('exitCode'),
            'failure_output': output_text(failed_output.strip()) if isinstance(failed_output, str) else None,
        }
        return checked(
            output == 'BB com espaço'
            and result.get('status') == 'exited'
            and type(result.get('exitCode')) is int
            and result.get('exitCode') == 23
            and isinstance(failed_output, str)
            and failed_output.strip() == 'BB_ERRO',
            observed,
        )

    def wait_idle(self, thread_id):
        def idle():
            status = bb.show_thread(thread_id)['thread']['status']
            checked(status != 'error', 'Thread em erro.')
            return status == 'idle'

        wait_for('thread ociosa', idle)

    def idle_cursor(self, thread_id):
        self.wait_idle(thread_id)
        return max((event['seq'] for event in bb.log_events(thread_id)), default=0)

    def turn(self):
        thread_id = self.thread()
        cursor = self.idle_cursor(thread_id)
        effect = str(uuid4())
        marker = f'superagent-effect: {effect}'
        bb.tell(thread_id, f'{marker}\nResponda apenas BB_OK.', plan=False)

        def read():
            return next(bb.turn_events(thread_id, cursor), None)

        event, final, effects = wait_for('término do turno', read)
        events = list(bb.log_events(thread_id, cursor))
        requested = next(
            (
                item['seq']
                for item in events
                if item['type'] == 'client/turn/requested'
                and bb.text_contains_marker(item['data'].get('input'), marker)
            ),
            None,
        )
        started = next((item['seq'] for item in events if item['type'] == 'turn/started'), None)
        status = event['data'].get('status')
        observed = {
            'request_seq': requested,
            'start_seq': started,
            'end_seq': event['seq'],
            'status': status,
            'final': output_text(final) if isinstance(final, str) else None,
            'effect_ids': effects,
        }
        return checked(
            requested is not None
            and started is not None
            and requested < started < event['seq']
            and status == 'completed'
            and isinstance(final, str)
            and final.strip() == 'BB_OK'
            and effects == [effect],
            observed,
        )

    def active_message(self):
        thread_id = self.thread()

        def run_mode(mode):
            cursor = self.idle_cursor(thread_id)
            first, second = str(uuid4()), str(uuid4())
            bb.tell(
                thread_id,
                f'superagent-effect: {first}\nExecute sleep 15 e depois responda BB_OK. Não altere arquivos.',
                plan=False,
            )

            def active():
                for seq, _, _, effects in bb.turn_results(thread_id, cursor, include_active=True):
                    if first in effects:
                        return checked(seq is None, f'O turno terminou antes do envio em modo {mode}.')
                return False

            wait_for(f'turno ativo para {mode}', active)
            receipt = bb.tell(thread_id, f'superagent-effect: {second}\nResponda apenas BB_OK.', plan=False, mode=mode)

            def finished():
                turns = [(status, effects) for _, status, _, effects in bb.turn_results(thread_id, cursor)]
                return turns if any(second in effects for _, effects in turns) else None

            turns = wait_for(f'término dos pedidos em modo {mode}', finished)
            groups = [[first], [second]] if mode == 'queue' else [[first, second]]
            delivery = 'queued' if mode == 'queue' else 'sent'
            passed = receipt['delivery'] == delivery and turns == [('completed', group) for group in groups]
            return passed, {'delivery': receipt['delivery'], 'turns': turns, 'expected_effect_groups': groups}

        queue_passed, queue = run_mode('queue')
        auto_passed, auto = run_mode('auto')
        return checked(queue_passed and auto_passed, {'queue': queue, 'auto': auto})

    def tokens(self):
        thread_id = self.thread()
        self.wait_idle(thread_id)
        counters = bb.thread_token_usage(thread_id)
        return checked(counters is not None and len(counters) == 6 and all(type(n) is int for n in counters), counters)

    def plan(self):
        thread_id = self.thread()
        cursor = self.idle_cursor(thread_id)
        effect = str(uuid4())
        bb.tell(
            thread_id,
            f'superagent-effect: {effect}\nApresente um plano curto para verificar o diretório. '
            'Inclua a expressão ensaio-bb-plano no plano. Aguarde sem executar.',
            plan=True,
        )

        def capture():
            for interaction in bb.pending_interactions(thread_id):
                payload = interaction['payload']
                subject = payload.get('subject')
                if payload.get('kind') == 'approval' and isinstance(subject, dict) and subject.get('kind') == 'plan':
                    return 'interação', subject['plan']
            seq, final, effects = bb.next_completed_turn(thread_id, cursor)
            if seq is not None and effects[0] == effect:
                return 'mensagem', final
            return None

        source, plan = wait_for('plano legível pelo núcleo', capture)
        return checked(
            isinstance(plan, str) and 'ensaio-bb-plano' in plan,
            {'source': source, 'plan': output_text(plan) if isinstance(plan, str) else None},
        )

    def quiesce(self, thread_id, status):
        if status not in ('idle', 'error') or bb.pending_interactions(thread_id):
            bb.stop(thread_id)
            wait_for('parada da thread', lambda: bb.show_thread(thread_id)['thread']['status'] in ('idle', 'error'))

    def clean(self, thread_id, environment):
        self.cleanup_attempted.add(thread_id)
        bb.clean_thread_storage(environment, thread_id)

    def storage(self):
        thread_id = self.thread()
        shown = bb.show_thread(thread_id)
        self.quiesce(thread_id, shown['thread']['status'])
        env = self.environment_id(shown)
        base = self.cwd(env).rpartition('/plugins/')[0]
        path = f'{base}/thread-storage/{thread_id}'
        bb.terminal(env, ['test', '-d', path])
        self.clean(thread_id, env)
        bb.terminal(env, ['sh', '-c', '[ ! -e "$1" ] && [ ! -L "$1" ]', 'ensaio-bb', path])
        return {'path': redact(path), 'existed_before': True, 'exists_after': False}

    def dispose(self, thread_id):
        shown = None
        try:
            shown = bb.show_thread(thread_id)
            if shown['thread'].get('archivedAt') is not None:
                self.archive_attempted.add(thread_id)
                return False
            self.quiesce(thread_id, shown['thread']['status'])
        except Exception as error:
            self.cleanup_errors.append(f'{thread_id} parada: {error_detail(error)}')
        if shown is not None and thread_id not in self.cleanup_attempted:
            try:
                self.clean(thread_id, self.environment_id(shown))
            except Exception as error:
                self.cleanup_errors.append(f'{thread_id} limpeza: {error_detail(error)}')
        self.archive_attempted.add(thread_id)
        bb.archive(thread_id)
        return True

    def archive(self):
        thread_id = self.thread()
        before = list(bb.log_events(thread_id))
        checked(self.dispose(thread_id), 'A thread já estava arquivada antes da primeira chamada.')
        first_archived_at = bb.show_thread(thread_id)['thread'].get('archivedAt')
        bb.archive(thread_id)
        archived_at = bb.show_thread(thread_id)['thread'].get('archivedAt')
        after = list(bb.log_events(thread_id))
        preserved = bool(before) and after[: len(before)] == before
        return checked(
            bool(first_archived_at) and bool(archived_at) and preserved,
            {'first_archived_at': first_archived_at, 'archived_at': archived_at, 'log_preserved': preserved},
        )

    def finalize(self):
        thread_ids = {thread_id for thread_id in self.spawned.values() if thread_id is not None}
        if None in self.spawned.values():
            try:
                thread_ids.update(
                    thread['id'] for thread in bb.threads(self.settings.project) if thread.get('title') in self.spawned
                )
            except bb.BBError as error:
                self.cleanup_errors.append(f'Busca por threads criadas: {error_detail(error)}')
        for thread_id in sorted(thread_ids - self.archive_attempted):
            try:
                self.dispose(thread_id)
            except bb.BBError as error:
                self.cleanup_errors.append(f'{thread_id} arquivamento: {error_detail(error)}')
        return self.cleanup_errors


def main(argv=None):
    parser = argparse.ArgumentParser(description='Confere manualmente os contratos do Superagent com o BB real.')
    parser.add_argument('--project', required=True)
    parser.add_argument('--machine', required=True)
    parser.add_argument('--provider', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)
    rehearsal = Rehearsal(BBConfig(args.project, args.machine, args.provider, args.model))
    try:
        version = subprocess.run(
            ['bb', '--version'], capture_output=True, text=True, check=True, timeout=bb.CALL_TIMEOUT
        ).stdout.strip()
        return run(args.output, redact(version), rehearsal.contracts(), rehearsal.finalize)
    except (OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f'{error_detail(error)}\n')


if __name__ == '__main__':
    raise SystemExit(main())
