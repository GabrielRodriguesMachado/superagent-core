import argparse
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from superagent.adapters import _bb as bb
from superagent.common._config import BBConfig
from superagent.common._text import redact

TURN_TIMEOUT = 120
EVAL_QUESTION_TEXT = 'Resposta do ensaio. Escreva ensaio-bb-pergunta na resposta final.'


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
    return int(any(not row['passed'] for row in report['contracts']))


class Rehearsal:
    def __init__(self, settings):
        self.settings = settings
        self.spawned = {}
        self.thread_id = None
        self.cleanup_errors = []

    def contracts(self):
        return (
            (
                'lista-de-maquinas',
                'Cada máquina tem status textual, lastSeenAt numérico e protocolo recusado inteiro quando presente. '
                'Registra a versão atual do servidor quando disponível.',
                self.machine_list,
            ),
            ('base-valida', 'Worktree em origin/<branch padrão> com id, branchName e path.', self.valid_base),
            (
                'base-inexistente',
                'Spawn aceito, thread em erro sem ambiente e referência inválida no log.',
                self.missing_base,
            ),
            ('terminal', 'Saída, código de erro, argumento com espaço e diretório sob plugins/.', self.terminal),
            ('capturas', 'Listagem, SHA-256 e leitura confinada no host da thread.', self.evidence),
            ('turno', 'Pedido sem marcador, início, conclusão, resposta final e efeito inicial.', self.turn),
            (
                'lista-de-threads',
                'Thread na lista, sem cartão antes do pedido e com updatedAt diferente após o turno.',
                self.thread_list,
            ),
            (
                'modo-de-servico',
                'Os dois pedidos registram o modo solicitado. Sem opção, apenas observa os modos.',
                self.service_tier,
            ),
            (
                'mensagem-em-turno',
                'queue recebe queued com ID e inicia outro turno. auto recebe sent e entra no turno ativo.',
                self.active_message,
            ),
            ('tokens', 'Seis números inteiros após o turno.', self.tokens),
            ('plano', 'Plano legível pelo caminho de captura do núcleo.', self.plan),
            (
                'pergunta',
                'Cartão pendente respondido com texto livre e thread ociosa após o turno, ou turno sem cartão.',
                self.question,
            ),
            ('limpeza', 'A pasta existe antes da limpeza e desaparece depois.', self.storage),
            (
                'arquivamento',
                'Duas chamadas aceitas, archivedAt preenchido e eventos lidos pelo núcleo preservados.',
                self.archive,
            ),
        )

    def thread(self):
        return checked(self.thread_id is not None, self.thread_id or 'Thread da base válida indisponível.')

    def wait_environment(self):
        thread_id = self.thread()

        def read():
            shown = bb.show_thread(thread_id)
            checked(shown['thread']['status'] != 'error', 'Thread em erro durante a preparação do ambiente.')
            return shown.get('environment')

        env = wait_for('ambiente da thread', read)
        checked(
            isinstance(env, dict)
            and all(isinstance(env.get(key), str) and env[key] for key in ('id', 'branchName', 'path')),
            'Ambiente da thread inválido.',
        )
        return env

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

    def machine_list(self):
        machines = bb.machines()
        for machine in machines:
            checked(
                isinstance(machine.get('status'), str) and type(machine.get('lastSeenAt')) in (int, float),
                f"Máquina {redact(machine['name'])} sem status textual ou lastSeenAt numérico.",
            )
            rejected = machine.get('lastRejectedProtocolVersion')
            checked(rejected is None or type(rejected) is int, 'Versão de protocolo recusada inválida.')
        version = bb.server_version()
        return {'machines': len(machines), 'server_version': redact(version) if version else None}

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
        env = self.wait_environment()
        return {
            'base': base,
            'thread_id': self.thread_id,
            **{key: redact(env[key]) for key in ('id', 'branchName', 'path')},
        }

    def missing_base(self):
        sha = uuid4().hex + uuid4().hex[:8]
        thread_id = self.spawn(sha)

        def finished():
            shown = bb.show_thread(thread_id)
            return shown if shown['thread']['status'] in ('error', 'idle') else None

        shown = wait_for('fim da preparação da base inexistente', finished)
        status = shown['thread']['status']
        environment = shown.get('environment')
        environment_id = shown['thread'].get('environmentId')
        detail = next(
            (
                detail
                for event in bb.log_events(thread_id)
                if event['type'] == 'system/error'
                and isinstance(detail := event['data'].get('detail'), str)
                and f'invalid reference: {sha}' in detail
            ),
            None,
        )
        return checked(
            status == 'error' and environment is None and environment_id is None and detail is not None,
            {
                'base': sha,
                'thread_id': thread_id,
                'status': status,
                'environment_id': environment_id,
                'message': output_text(detail),
            },
        )

    @staticmethod
    def cwd(environment):
        cwd = bb.terminal(environment, ['pwd', '-P'])
        base, _, suffix = cwd.rpartition('/plugins/')
        checked(base.startswith('/') and bool(suffix), redact(cwd))
        return cwd

    def terminal(self):
        env = self.wait_environment()['id']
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
        effect = str(uuid4())

        def read():
            return next(bb.turn_events(thread_id, initial_effect_id=effect), None)

        event, final, effects = wait_for('término do turno', read)
        events = list(bb.log_events(thread_id))
        request = next((item for item in events if item['type'] == 'client/turn/requested'), None)
        requested = request['seq'] if request else None
        has_marker = request is not None and bb.text_contains_marker(
            request['data'].get('input', []), 'superagent-effect:'
        )
        started = next((item['seq'] for item in events if item['type'] == 'turn/started'), None)
        status = event['data'].get('status')
        observed = {
            'request_seq': requested,
            'start_seq': started,
            'end_seq': event['seq'],
            'status': status,
            'final': output_text(final) if isinstance(final, str) else None,
            'request_has_marker': has_marker,
            'effect_ids': effects,
        }
        return checked(
            requested is not None
            and not has_marker
            and started is not None
            and requested < started < event['seq']
            and status == 'completed'
            and isinstance(final, str)
            and final.strip() == 'BB_OK'
            and effects == [effect],
            observed,
        )

    def listed_thread(self, thread_id):
        threads = bb.live_threads(self.settings.project)
        thread = next((item for item in threads if item['id'] == thread_id), None)
        checked(thread is not None, f'Thread {thread_id} ausente da lista.')
        return thread

    def thread_list(self):
        thread_id = self.thread()
        cursor = self.idle_cursor(thread_id)
        before = self.listed_thread(thread_id)
        checked(not before['hasPendingInteraction'], 'Thread do ensaio tem cartão pendente antes do pedido.')
        effect = str(uuid4())
        bb.tell(thread_id, f'superagent-effect: {effect}\nResponda apenas BB_OK.', plan=False)
        wait_for(
            'término do turno do pedido da lista de threads',
            lambda: any(
                status == 'completed' and effect in effects
                for _, status, _, effects in bb.turn_results(thread_id, cursor)
            ),
        )
        self.wait_idle(thread_id)
        after = self.listed_thread(thread_id)
        return checked(
            before['updatedAt'] != after['updatedAt'],
            {'updatedAt_before': before['updatedAt'], 'updatedAt_after': after['updatedAt']},
        )

    def service_tier(self):
        thread_id = self.thread()
        self.wait_idle(thread_id)
        events = list(bb.log_events(thread_id))
        spawned = next((event for event in events if event['type'] == 'client/turn/requested'), None)
        checked(spawned is not None, 'Pedido inicial ausente no log da thread.')
        cursor = events[-1]['seq']
        marker = f'superagent-effect: {uuid4()}'
        bb.tell(thread_id, f'{marker}\nResponda apenas BB_OK.', plan=False)

        def requested():
            return next(
                (
                    event
                    for event in bb.log_events(thread_id, cursor)
                    if event['type'] == 'client/turn/requested'
                    and bb.text_contains_marker(event['data'].get('input') or [], marker)
                ),
                None,
            )

        sent = wait_for('segundo pedido no log da thread', requested)
        observed = {}
        modes = []
        for name, event in (('spawn', spawned), ('tell', sent)):
            execution = event['data'].get('execution')
            value = execution.get('serviceTier') if isinstance(execution, dict) else None
            mode = value if isinstance(value, str) else None
            modes.append(mode)
            observed[name] = {'request_seq': event['seq'], 'service_tier': output_text(mode)}
        expected = self.settings.service_tier
        return checked(expected is None or modes == [expected, expected], observed)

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
            delivery = receipt['delivery']
            observed = {'delivery': delivery, 'turns': turns, 'expected_effect_groups': groups}
            if mode == 'queue':
                queue_id = receipt.get('queue_id')
                observed['queue_id'] = queue_id
                delivered = delivery == 'queued' and bool(queue_id)
            else:
                delivered = delivery == 'sent'
            return delivered and turns == [('completed', group) for group in groups], observed

        queue_passed, queue = run_mode('queue')
        auto_passed, auto = run_mode('auto')
        return checked(queue_passed and auto_passed, {'queue': queue, 'auto': auto})

    def tokens(self):
        thread_id = self.thread()
        self.wait_idle(thread_id)
        counters = bb.thread_token_usage(thread_id)
        return checked(
            counters is not None and len(counters) == 6 and all(type(count) is int for count in counters), counters
        )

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
            seq, final, effects = bb.next_completed_turn(thread_id, cursor)
            if seq is not None and effects[0] == effect:
                return 'mensagem', final
            for interaction in bb.pending_interactions(thread_id):
                payload = interaction['payload']
                subject = payload.get('subject')
                if payload.get('kind') == 'approval' and isinstance(subject, dict) and subject.get('kind') == 'plan':
                    return 'interação', subject['plan']
            return None

        source, plan = wait_for('plano legível pelo núcleo', capture)
        active = [ids for seq, _, _, ids in bb.turn_results(thread_id, cursor, include_active=True) if seq is None]
        linked = source == 'mensagem' or any(effect in ids for ids in active)
        return checked(
            isinstance(plan, str) and 'ensaio-bb-plano' in plan and linked,
            {'source': source, 'linked': linked, 'plan': output_text(plan) if isinstance(plan, str) else None},
        )

    def question(self):
        thread_id = self.thread()
        cursor = self.idle_cursor(thread_id)
        effect = str(uuid4())
        bb.tell(
            thread_id,
            f'superagent-effect: {effect}\nUse a ferramenta de pergunta ao usuário com uma pergunta de duas opções: '
            'azul ou verde. Depois da resposta, escreva ensaio-bb-pergunta na resposta final.',
            plan=False,
        )

        def capture():
            for interaction in bb.pending_interactions(thread_id):
                if interaction['payload'].get('kind') == 'user_question':
                    return 'cartão', interaction
            seq, final, effects = bb.next_completed_turn(thread_id, cursor)
            if seq is not None and effects[0] == effect:
                return 'turno', final
            return None

        source, found = wait_for('pergunta do agente ou turno sem cartão', capture)
        if source == 'turno':
            return {'cartao': False, 'resposta final': output_text(found)}
        free_text = bb.accepts_free_text(found)
        checked(free_text, {'cartao': True, 'texto livre': free_text})
        pending = self.listed_thread(thread_id)['hasPendingInteraction']
        checked(pending, {'cartao': True, 'hasPendingInteraction': pending})
        receipt = bb.answer_questions(found, thread_id, EVAL_QUESTION_TEXT)

        def final_answer():
            seq, final, effects = bb.next_completed_turn(thread_id, cursor)
            if seq is not None and effects[0] == effect:
                return (final,)
            return None

        (final,) = wait_for('resposta final após a pergunta', final_answer)
        self.wait_idle(thread_id)
        return checked(
            'ensaio-bb-pergunta' in (final or ''),
            {
                'cartao': True,
                'hasPendingInteraction': pending,
                'recibo': receipt['status'],
                'resposta final': output_text(final),
            },
        )

    def quiesce(self, thread_id, status):
        if status not in ('idle', 'error') or bb.pending_interactions(thread_id):
            bb.stop(thread_id)
            wait_for('parada da thread', lambda: bb.show_thread(thread_id)['thread']['status'] in ('idle', 'error'))

    def storage(self):
        thread_id = self.thread()
        env = self.wait_environment()['id']
        shown = bb.show_thread(thread_id)
        self.quiesce(thread_id, shown['thread']['status'])
        base = self.cwd(env).rpartition('/plugins/')[0]
        path = f'{base}/thread-storage/{thread_id}'
        bb.terminal(env, ['test', '-d', path])
        bb.clean_thread_storage(env, thread_id)
        bb.terminal(env, ['sh', '-c', '[ ! -e "$1" ] && [ ! -L "$1" ]', 'ensaio-bb', path])
        return {'path': redact(path), 'existed_before': True, 'exists_after': False}

    def evidence(self):
        thread_id = self.thread()
        env = self.wait_environment()
        path = f"{self.cwd(env['id']).rpartition('/plugins/')[0]}/thread-storage/{thread_id}/evidence"
        checked(bb.list_evidence(env['id'], thread_id) == (path, []), 'Pasta de capturas de ensaio já contém arquivos.')
        prepare = 'mkdir -p "$1" && printf BB > "$1/captura.png" && printf BB > "$1/../fora.txt"'
        bb.terminal(env['id'], ['sh', '-c', prepare, 'ensaio-bb', path])
        root, entries = bb.list_evidence(env['id'], thread_id)
        data = bb.read_evidence_file(env['hostId'], root, 'captura.png')
        try:
            bb.read_evidence_file(env['hostId'], root, '../fora.txt')
        except bb.BBError:
            expected = {'name': 'captura.png', 'reason': 'ok', 'sha256': hashlib.sha256(b'BB').hexdigest()}
            checked(root == path and data == b'BB' and entries == [expected], entries)
            caption = 'captura.png: Ação'
            prepare_caption = 'printf "%s" "$2" > "$1/captions.txt"'
            bb.terminal(env['id'], ['sh', '-c', prepare_caption, 'ensaio-bb', path, caption])
            root, entries = bb.list_evidence(env['id'], thread_id)
            data = bb.read_evidence_file(env['hostId'], root, 'captions.txt')
            metadata = {'name': 'captions.txt', 'reason': 'legendas', 'sha256': '-'}
            checked(entries == [metadata, expected] and data == caption.encode(), entries)
        else:
            raise Mismatch('BB permitiu ler fora da pasta evidence.')
        try:
            bb.read_evidence_file(env['hostId'], root, 'ausente.txt')
        except bb.BBError as error:
            checked(str(error).startswith('BB ENOENT:'), redact(str(error)))
        else:
            raise Mismatch('BB permitiu ler um arquivo ausente em evidence.')
        prepare_invalid = r'printf "\377" > "$1/captions.txt"'
        bb.terminal(env['id'], ['sh', '-c', prepare_invalid, 'ensaio-bb', path])
        checked(
            bb.read_evidence_file(env['hostId'], root, 'captions.txt') == b'\xff', 'BB alterou bytes fora de UTF-8.'
        )
        return entries

    def dispose(self, thread_id):
        shown = None
        try:
            shown = bb.show_thread(thread_id)
            if shown['thread'].get('archivedAt') is not None:
                return False
            self.quiesce(thread_id, shown['thread']['status'])
        except Exception as error:
            self.cleanup_errors.append(f'{thread_id} parada: {error_detail(error)}')
        if shown is not None and (env := shown.get('environment')) is not None:
            try:
                bb.clean_thread_storage(env['id'], thread_id)
            except Exception as error:
                self.cleanup_errors.append(f'{thread_id} limpeza: {error_detail(error)}')
        bb.archive(thread_id)
        return True

    def archive(self):
        thread_id = self.thread()
        core_types = {
            'client/turn/requested',
            'turn/started',
            'turn/completed',
            'item/completed',
            'thread/tokenUsage/updated',
        }
        before = [(event['seq'], event['type']) for event in bb.log_events(thread_id)]
        checked(self.dispose(thread_id), 'A thread já estava arquivada antes da primeira chamada.')
        first_archived_at = bb.show_thread(thread_id)['thread'].get('archivedAt')
        bb.archive(thread_id)
        archived_at = bb.show_thread(thread_id)['thread'].get('archivedAt')
        after = [(event['seq'], event['type']) for event in bb.log_events(thread_id)]
        core_before = [event for event in before if event[1] in core_types]
        core_after = [event for event in after if event[1] in core_types]
        preserved = bool(core_before) and core_after[: len(core_before)] == core_before
        other_events_missing = len({event for event in before if event[1] not in core_types}.difference(after))
        return checked(
            bool(first_archived_at) and bool(archived_at) and preserved,
            {
                'first_archived_at': first_archived_at,
                'archived_at': archived_at,
                'log_preserved': preserved,
                'other_events_missing': other_events_missing,
            },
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
        for thread_id in sorted(thread_ids):
            try:
                self.dispose(thread_id)
            except bb.BBError as error:
                self.cleanup_errors.append(f'{thread_id} arquivamento: {error_detail(error)}')
        return self.cleanup_errors


def rehearsal_calls_bb_without_sender_thread():
    os.environ.pop('BB_THREAD_ID', None)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Confere manualmente os contratos do Superagent com o BB real.')
    parser.add_argument('--project', required=True)
    parser.add_argument('--machine', required=True)
    parser.add_argument('--provider', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--service-tier')
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)
    rehearsal_calls_bb_without_sender_thread()
    rehearsal = Rehearsal(
        BBConfig(args.project, args.machine, args.provider, args.model, service_tier=args.service_tier)
    )
    try:
        version = bb.local_version()
        if not version:
            parser.exit(1, 'Versão local do BB indisponível.\n')
        return run(args.output, redact(version), rehearsal.contracts(), rehearsal.finalize)
    except OSError as error:
        parser.exit(1, f'{error_detail(error)}\n')


if __name__ == '__main__':
    raise SystemExit(main())
