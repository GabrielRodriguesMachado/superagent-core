# Laço contínuo

## Para que serve

O comando `run` mantém o núcleo em execução: repete os passos de um ciclo, no mesmo processo, com uma espera entre os ciclos.

## Como funciona hoje

### O ciclo

Execute o núcleo continuamente com intervalo de 60 segundos:

```sh
.venv/bin/python -m superagent.cli run --config config.toml --database superagent.sqlite3 --interval 60
```

No início de cada ciclo, o comando verifica se o arquivo mudou. Se mudou, relê e valida o TOML.
O ciclo percorre os repositórios na ordem do TOML, com o principal primeiro.
Cada ciclo executa todos os `ingest`, todos os `route` quando `policy = "router"`, um `sync` e todos os `dispatch`.
Cada `ingest`, `route` e `dispatch` recebe o repositório e o projeto BB correspondentes.
`sync` executa uma vez por ciclo, sobre o banco inteiro.
No modo webhook, cada repositório mantém sua própria contagem do intervalo de conferência das listas.
A configuração válida vale para todos os passos daquele ciclo e para as novas requisições HTTP de webhook, página e memória.
Repositórios que continuam no arquivo conservam seu prazo de reconciliação.
Um spawn pendente usa o modelo vigente no ciclo do envio. Cada thread já iniciada conserva o modelo recebido no spawn.
Mudanças nas variáveis de ambiente e nas opções de linha de comando exigem reinício.
Após o último passo, o laço espera o `--interval`.
Se houver um efeito ainda pendente com `created_at` igual ou posterior ao início do ciclo, a espera é de 1 segundo.
Após três esperas curtas consecutivas, o laço usa o `--interval`. Qualquer espera pelo `--interval` reinicia a contagem.
Se a consulta ao SQLite falhar, o laço usa o `--interval` e continua.
O sinal de parada e o aviso do webhook ou do BB podem antecipar o fim da espera.
Os comandos individuais continuam disponíveis e podem executar junto do laço, com as transações existentes.

### Saída de cada passo

Se a gravação dos valores observados ou das mudanças falhar na partida, `run` imprime uma linha JSON com `step` igual a `config`.
A linha traz o instante da partida em `time` e `Falha ao gravar as mudanças da configuração.` em `error`.
O núcleo segue com a configuração carregada.

Quando o arquivo muda, o laço registra uma linha JSON com `step` igual a `config`.
Se a releitura tiver sucesso, `result` informa `Configuração relida.`.
Se a releitura falhar, `error` informa o motivo e o ciclo segue com a última configuração válida.
Sem mudança no arquivo, o laço não registra releitura.

Após cada passo, stdout recebe uma linha JSON com `time` em ISO 8601 UTC, `step` e `result`.
As linhas de `ingest`, `route` e `dispatch` também contêm `repository`, inclusive em caso de erro:

```json
{"time":"2026-01-02T00:00:00+00:00","step":"ingest","repository":"acme/outro","result":{"status":"ignored","message":"Fonte GitHub ignorada pela política."}}
```

Se o passo lançar `SuperagentError`, a linha contém `error`.
No modo webhook, `result` também aparece quando há relatório de processamento das entregas.
Antes de imprimir o JSON, o núcleo aplica `redact` aos campos de texto `error` da linha, inclusive aos itens das listas.
Os comandos avulsos `ingest`, `route`, `sync` e `dispatch` aplicam o mesmo filtro aos seus resultados.

### Estado do núcleo

Este exemplo consulta o estado de um laço com intervalo de 60 segundos.

```sh
.venv/bin/python -m superagent.cli status --config config.toml --database superagent.sqlite3 --interval 60
```

Para consultar o estado de outra máquina, use o [atalho remoto pelo BB](../comandos.md#uso-remoto-pelo-bb).

Ao terminar cada passo, `run` grava a batida no banco. Cada par de repositório e passo conserva apenas o último instante UTC e a contagem de falhas daquela execução.
O laço soma as falhas informadas no resultado do passo. Se o passo lançar `SuperagentError`, soma também esse erro, inclusive quando a ingestão devolver um resultado parcial.
O `sync` executa uma vez e registra o mesmo instante e total global de falhas em cada repositório.
Se a gravação falhar, o ciclo continua.

O comando `status` lê a configuração e abre o banco somente para leitura. Ele não consulta o GitHub, o BB nem os modelos.
A saída padrão é texto. A opção `--json` apresenta os mesmos dados em JSON.

- **Versão e modelos.** O comando mostra o commit de `SUPERAGENT_COMMIT`, o modelo e o esforço do worker e os modelos do router, revisor e agente de notas.
  Quando `bb.service_tier` está preenchida, a linha do worker mostra `modo: VALOR`. Em JSON, `models.service_tier` contém o valor configurado ou `null`.
- **Contagens do banco.** O comando conta tarefas abertas, efeitos pendentes e efeitos incertos. O total incerto inclui efeitos `inflight` sem recibo, como no despacho.
  O comando conta separadamente as revisões e as rodadas de notas nos estados `pending` e `running`.
  Se a tarefa ou o PR já encerrou, sua revisão sai da contagem.
- **Passos por repositório.** Cada passo habilitado mostra sua última batida e suas falhas. Antes da primeira batida, o texto indica “sem batida” e o JSON usa `null`.
  Quando a política desativa o router, o relatório omite o passo `route`.
- **Atraso.** Informe em `--interval` o intervalo do laço, em segundos inteiros positivos. O comando marca atraso somente quando a idade da batida supera três intervalos.
  Para 60 segundos, uma batida com 180 segundos ainda está no limite. Sem a opção, o comando omite a marca.
- **Router por repositório.** Com o router ativo, o comando mostra as chamadas que consomem o orçamento do dia UTC e o `daily_event_limit` configurado.

### Parada

`SIGTERM` e `SIGINT` deixam o passo atual terminar e impedem o início de outro passo.
O tratador apenas registra a parada, sem adquirir locks. Durante a espera entre ciclos, o comando verifica essa marca a cada 100 ms.
Nessa espera, os sinais encerram o comando em até um segundo. A parada solicitada encerra o receptor de webhook e retorna código 0.

## Configuração

`--interval` é obrigatório, inteiro e maior que zero, sem valor padrão.
Para usar sempre o `--interval`, configure [`quick_follow_up`](../configuracao.md#quick_follow_up) como `false`.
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
