# Laço contínuo

## Para que serve

O comando `run` mantém o núcleo em execução: repete os passos de um ciclo, no mesmo processo, com uma espera entre os ciclos.

## Como funciona hoje

### O ciclo

Execute o núcleo continuamente com intervalo de 60 segundos:

```sh
.venv/bin/python -m superagent.cli run --config config.toml --database superagent.sqlite3 --interval 60
```

O comando lê a configuração uma vez e executa `ingest`, `sync` e `dispatch`, nessa ordem, no mesmo processo.
Com `policy = "router"`, executa `route` entre `ingest` e `sync`, com o mesmo formato de linha JSON.
Após o último passo, espera o intervalo informado antes do próximo ciclo.
Os comandos individuais continuam disponíveis e podem executar junto do laço, com as transações existentes.

### Saída de cada passo

Após cada passo, stdout recebe uma linha JSON com `time` em ISO 8601 UTC, `step` e `result`:

```json
{"time":"2026-01-02T00:00:00+00:00","step":"ingest","result":{"status":"ignored","message":"Fonte GitHub ignorada pela política."}}
```

Se o passo lançar `SuperagentError`, a linha contém `error`.
No modo webhook, `result` também aparece quando há relatório de processamento das entregas.

### Parada

`SIGTERM` e `SIGINT` deixam o passo atual terminar e impedem o início de outro passo.
O tratador apenas registra a parada, sem adquirir locks. Durante a espera entre ciclos, o comando verifica essa marca a cada 100 ms.
Nessa espera, os sinais encerram o comando em até um segundo. A parada solicitada encerra o receptor de webhook e retorna código 0.

## Configuração

`--interval` é obrigatório, inteiro e maior que zero, sem valor padrão.
As opções de cópia do banco estão em [banco e cópias](banco-e-copias.md#cópias-agendadas).
As opções de webhook estão em [ingestão e webhook](ingestao-e-webhook.md#recebimento-por-webhook).
A credencial da API continua somente na variável `SUPERAGENT_GITHUB_TOKEN`.

## Falhas e limites

Um passo que lança `SuperagentError` não encerra o laço.
Os passos seguintes e os próximos ciclos continuam. Resultados com `tasks_failed` também mantêm o laço ativo.
O limite de taxa mantém o resultado normal e o prazo persistido em `next_poll_at`.
Uma exceção inesperada encerra o processo com código de erro e traceback; o ambiente deve reiniciá-lo.

## Onde está no código

- `superagent/cli.py`: comando `run`, opções, linha JSON de cada passo e parada por sinal.
- `tests/test_run.py`: testes da área.
